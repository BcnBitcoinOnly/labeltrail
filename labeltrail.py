#!/usr/bin/env python3
"""BIP-329 labels from many wallets: merge, search and UTXO origin.

  labeltrail.py merge [-l DIR] -o master.jsonl
  labeltrail.py find  [-l DIR] TEXT
  labeltrail.py trace [-l DIR] [-s host:port] [--dot g.dot] REF...
  labeltrail.py report [-l DIR] [-s host:port] [-o utxos.html]
  labeltrail.py check [-l DIR] [-s host:port]

-l (repeatable) is a file or a directory; by default, the current
directory. BIP-329 exports (.jsonl: Sparrow and others) and old Electrum
exports (.json, object {txid|address: label}) are accepted. The file
name, without "-labels", is the wallet name.

REF is txid:vout, a txid (all its outputs) or an address (its current
UTXOs). trace queries your own Electrum server (Fulcrum, electrs) and
walks the inputs backwards through your outputs until it reaches external
ones: where the coins came in. report does that for every live UTXO in
the exports and builds an HTML page with an index and a graph per UTXO.
check compares, per wallet, the balance in the export with the live UTXOs
found: a difference means a stale export.

--lang en|es|ca (or $LABELTRAIL_LANG) picks the language of messages and
of the report; English by default.
Stdlib only.
"""
import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.request
from collections import deque
from functools import lru_cache
from http.client import HTTPException
from urllib.parse import urlsplit

KEYS = ("tx", "addr", "output", "input", "pubkey", "xpub")
HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
OUTREF = re.compile(r"^[0-9a-fA-F]{64}:\d+$")

# ---------------------------------------------------------------- i18n

LANGS = ("en", "es", "ca")
LANG = "en"

DOC_ES = """\
Labels BIP-329 de muchas billeteras: merge, búsqueda y origen de UTXOs.

  labeltrail.py merge [-l DIR] -o master.jsonl
  labeltrail.py find  [-l DIR] TEXTO
  labeltrail.py trace [-l DIR] [-s host:puerto] [--dot g.dot] REF...
  labeltrail.py report [-l DIR] [-s host:puerto] [-o utxos.html]
  labeltrail.py check [-l DIR] [-s host:puerto]

-l (repetible) es un archivo o un directorio; por defecto, el directorio
actual. Se aceptan exports BIP-329 (.jsonl: Sparrow y otros) y exports
viejos de Electrum (.json, objeto {txid|dirección: label}). El nombre del
archivo, sin "-labels", es el nombre de la billetera.

REF es txid:vout, un txid (todas sus salidas) o una dirección (sus UTXOs
actuales). trace consulta un servidor Electrum propio (Fulcrum, electrs) y
recorre las entradas hacia atrás por tus outputs hasta llegar a lo externo:
por dónde entró la plata. report hace eso para todos los UTXOs vivos de los
exports y arma un HTML con índice y un grafo por UTXO. check compara, por
billetera, el saldo del export con los UTXOs vivos encontrados: si difieren,
el export está viejo.

--lang en|es|ca (o $LABELTRAIL_LANG) elige el idioma de los mensajes y del
reporte; inglés por defecto.
Solo stdlib.
"""

DOC_CA = """\
Etiquetes BIP-329 de moltes carteres: fusió, cerca i origen d'UTXOs.

  labeltrail.py merge [-l DIR] -o master.jsonl
  labeltrail.py find  [-l DIR] TEXT
  labeltrail.py trace [-l DIR] [-s host:port] [--dot g.dot] REF...
  labeltrail.py report [-l DIR] [-s host:port] [-o utxos.html]
  labeltrail.py check [-l DIR] [-s host:port]

-l (repetible) és un fitxer o un directori; per defecte, el directori
actual. S'accepten exports BIP-329 (.jsonl: Sparrow i altres) i exports
antics d'Electrum (.json, objecte {txid|adreça: etiqueta}). El nom del
fitxer, sense "-labels", és el nom de la cartera.

REF és txid:vout, un txid (totes les seves sortides) o una adreça (els seus
UTXOs actuals). trace consulta un servidor Electrum propi (Fulcrum, electrs)
i recorre les entrades cap enrere pels teus outputs fins arribar a l'extern:
per on van entrar els diners. report ho fa per a tots els UTXOs vius dels
exports i genera un HTML amb índex i un graf per UTXO. check compara, per
cartera, el saldo de l'export amb els UTXOs vius trobats: si difereixen,
l'export és antic.

--lang en|es|ca (o $LABELTRAIL_LANG) tria l'idioma dels missatges i de
l'informe; anglès per defecte.
Només stdlib.
"""

MSG = {
    "en": {
        "doc": __doc__,
        # errors and progress
        "no_files": "no label files found (.jsonl/.json)",
        "bad_json": "{path}:{n}: invalid JSON: {err}",
        "no_type_ref": "{path}:{n}: record without type/ref, skipped",
        "conflict": "conflict {typ} {ref}: {a!r} + {b!r}",
        "server_closed": "the server closed the connection",
        "bad_b58": "invalid base58 checksum: {s}",
        "bad_bech32": "invalid bech32 checksum: {s}",
        "bad_addr": "unsupported address: {s}",
        "no_utxos": "{ref}: no UTXOs",
        "merged": "{n} records -> {out} ({c} conflicts)",
        "merge_readback": "warning: {out} is inside a scanned folder; later"
                          " runs will read it back as wallet {w!r}. Write"
                          " it somewhere else.",
        "bad_lang": "LABELTRAIL_LANG={lang}: unsupported language"
                    " (use en, es or ca)",
        "graph_written": "graph -> {path} ({n} nodes)",
        "live_utxos": "{n} live UTXOs in {w} wallets",
        "h_check": "per wallet: exported balance vs live UTXOs found",
        "check_head": "wallet | txs | outputs | live | live BTC | export BTC",
        "check_diff": "  ^ differs: the export may be stale (re-export"
                      " after Sparrow syncs) or this is a labeltrail bug",
        "check_none": "{w}: no outputs (not a Sparrow export), skipped",
        "report_written": "report -> {path}",
        "no_dot": "warning: without Graphviz (dot) there are no graphs,"
                  " text only",
        # trace tree and graph
        "seen": "(already seen)",
        "external": "external",
        "cut_depth": "... stopped at max depth ({n})",
        "cut_nodes": "... stopped at max nodes ({n})",
        "inputs": "inputs ({n}):",
        # HTML report
        "no_label": "(no label)",
        "prev": "← previous",
        "next": "next →",
        "index": "index",
        "index_title": "Index",
        "text_tree": "text tree",
        "lg_entry": "entry (received from outside)",
        "lg_own_labeled": "own, labeled",
        "lg_own": "own",
        "th_wallet": "wallet",
        "th_label": "label",
        "th_entries": "entry points",
        # CLI help
        "mv_path": "PATH",
        "mv_file": "FILE",
        "h_lang": "language of messages and report: en, es, ca"
                  " (default: $LABELTRAIL_LANG or en)",
        "h_labels": "file or directory (repeatable; default: .)",
        "h_server": "Electrum server host:port"
                    " (default: $LABELTRAIL_SERVER or 127.0.0.1:50001)",
        "h_ssl": "connect with TLS",
        "h_insecure": "TLS without verifying the certificate; prints its SHA-256",
        "h_fingerprint": "SHA-256 of the server certificate (self-signed"
                         " Fulcrum); implies TLS. Default:"
                         " $LABELTRAIL_FINGERPRINT",
        "fp_hint": "certificate not verified; to pin it: --fingerprint {fp}",
        "fp_mismatch": "the certificate of {server} does not match"
                       " --fingerprint (it is {fp})",
        "h_max_depth": "maximum depth of the walk (default: 15)",
        "h_max_nodes": "per UTXO in report, total in trace (default: 300)",
        "h_all": "keep walking back through external outputs too",
        "h_merge": "merge everything into a single BIP-329 file",
        "h_out": "output file",
        "h_quiet": "do not list every conflict",
        "h_find": "search labels by text",
        "h_text": "text to search for (case-insensitive)",
        "h_trace": "trace the origin of UTXOs",
        "forward": "Follow confirmed spends from an address",
        "no_receipts": "No confirmed receipts through the end date",
        "window": "Inclusive UTC block dates",
        "possible": "Possible consolidations",
        "warn": "Branches do not prove ownership or change.",
        "cut": "Incomplete: limit or unavailable history",
        "time_cut": ("Partial coverage: block timestamps can go backward. Pruning receipts or "
                     "spends after --until may hide descendants dated within the window."),
        "live": "No confirmed spend",
        "later": "Spent after window",
        "invalid": "Check dates, address and limits",
        "history_limit": "Address history too large",
        "bad_history": "Malformed address history",
        "api": "Mempool API base URL instead of Electrum",
        "h_dot": "also write the graph as Graphviz (.dot)",
        "h_refs": "txid:vout, txid or address",
        "h_report": "every live UTXO in one HTML file",
        "h_no_graph": "text only, no Graphviz",
    },
    "es": {
        "doc": DOC_ES,
        "no_files": "no encontré archivos de labels (.jsonl/.json)",
        "bad_json": "{path}:{n}: JSON inválido: {err}",
        "no_type_ref": "{path}:{n}: registro sin type/ref, omitido",
        "conflict": "conflicto {typ} {ref}: {a!r} + {b!r}",
        "server_closed": "el servidor cerró la conexión",
        "bad_b58": "checksum base58 inválido: {s}",
        "bad_bech32": "checksum bech32 inválido: {s}",
        "bad_addr": "dirección no soportada: {s}",
        "no_utxos": "{ref}: sin UTXOs",
        "merged": "{n} registros -> {out} ({c} conflictos)",
        "merge_readback": "aviso: {out} está dentro de una carpeta escaneada;"
                          " las próximas corridas lo van a leer como la"
                          " billetera {w!r}. Escribilo en otro lado.",
        "bad_lang": "LABELTRAIL_LANG={lang}: idioma no soportado"
                    " (usar en, es o ca)",
        "graph_written": "grafo -> {path} ({n} nodos)",
        "live_utxos": "{n} UTXOs vivos en {w} billeteras",
        "h_check": "por billetera: saldo exportado vs UTXOs vivos encontrados",
        "check_head": "billetera | txs | outputs | vivos | BTC vivos"
                      " | BTC export",
        "check_diff": "  ^ no coincide: el export puede estar viejo (exportar"
                      " de nuevo con Sparrow sincronizado) o es un bug de"
                      " labeltrail",
        "check_none": "{w}: sin outputs (no es un export de Sparrow),"
                      " salteado",
        "report_written": "reporte -> {path}",
        "no_dot": "aviso: sin Graphviz (dot) no hay grafos, solo texto",
        "seen": "(ya visto)",
        "external": "externo",
        "cut_depth": "... corte por profundidad ({n})",
        "cut_nodes": "... corte por cantidad de nodos ({n})",
        "inputs": "entradas ({n}):",
        "no_label": "(sin label)",
        "prev": "← anterior",
        "next": "siguiente →",
        "index": "índice",
        "index_title": "Índice",
        "text_tree": "árbol en texto",
        "lg_entry": "entrada (recibió de afuera)",
        "lg_own_labeled": "propio con label",
        "lg_own": "propio",
        "th_wallet": "billetera",
        "th_label": "label",
        "th_entries": "entradas",
        "mv_path": "RUTA",
        "mv_file": "ARCHIVO",
        "h_lang": "idioma de mensajes y reporte: en, es, ca"
                  " (default: $LABELTRAIL_LANG o en)",
        "h_labels": "archivo o directorio (repetible; default: .)",
        "h_server": "servidor Electrum host:puerto"
                    " (default: $LABELTRAIL_SERVER o 127.0.0.1:50001)",
        "h_ssl": "conectar con TLS",
        "h_insecure": "TLS sin verificar el certificado; imprime su SHA-256",
        "h_fingerprint": "SHA-256 del certificado del servidor (Fulcrum"
                         " autofirmado); implica TLS. Default:"
                         " $LABELTRAIL_FINGERPRINT",
        "fp_hint": "certificado sin verificar; para fijarlo:"
                   " --fingerprint {fp}",
        "fp_mismatch": "el certificado de {server} no coincide con"
                       " --fingerprint (es {fp})",
        "h_max_depth": "profundidad máxima del recorrido (default: 15)",
        "h_max_nodes": "por UTXO en report, total en trace (default: 300)",
        "h_all": "seguir subiendo también por lo externo",
        "h_merge": "junta todo en un BIP-329 único",
        "h_out": "archivo de salida",
        "h_quiet": "no listar cada conflicto",
        "h_find": "busca labels por texto",
        "h_text": "texto a buscar (sin distinguir mayúsculas)",
        "h_trace": "rastrea el origen de UTXOs",
        "forward": "Seguir gastos confirmados desde una dirección",
        "no_receipts": "Sin ingresos confirmados hasta la fecha final",
        "window": "Fechas de bloque UTC inclusivas",
        "possible": "Posibles consolidaciones",
        "warn": "Las ramas no prueban titularidad ni cambio.",
        "cut": "Incompleto: límite o historial no disponible",
        "time_cut": ("Cobertura parcial: las marcas de tiempo de los bloques pueden retroceder. "
                     "Omitir ingresos o gastos posteriores a --until puede ocultar transacciones "
                     "descendientes con fecha dentro del intervalo."),
        "live": "Sin gasto confirmado",
        "later": "Gastado después del intervalo",
        "invalid": "Revisá fechas, dirección y límites",
        "history_limit": "Historial de dirección demasiado grande",
        "bad_history": "Historial de dirección malformado",
        "api": "URL base de la API de Mempool en vez de Electrum",
        "h_dot": "además escribe el grafo en Graphviz (.dot)",
        "h_refs": "txid:vout, txid o dirección",
        "h_report": "todos los UTXOs vivos en un HTML",
        "h_no_graph": "solo texto, sin Graphviz",
    },
    "ca": {
        "doc": DOC_CA,
        "no_files": "no he trobat fitxers d'etiquetes (.jsonl/.json)",
        "bad_json": "{path}:{n}: JSON no vàlid: {err}",
        "no_type_ref": "{path}:{n}: registre sense type/ref, omès",
        "conflict": "conflicte {typ} {ref}: {a!r} + {b!r}",
        "server_closed": "el servidor ha tancat la connexió",
        "bad_b58": "checksum base58 no vàlid: {s}",
        "bad_bech32": "checksum bech32 no vàlid: {s}",
        "bad_addr": "adreça no suportada: {s}",
        "no_utxos": "{ref}: sense UTXOs",
        "merged": "{n} registres -> {out} ({c} conflictes)",
        "merge_readback": "avís: {out} és dins d'una carpeta escanejada; les"
                          " properes execucions el llegiran com la cartera"
                          " {w!r}. Escriu-lo en un altre lloc.",
        "bad_lang": "LABELTRAIL_LANG={lang}: idioma no suportat"
                    " (fes servir en, es o ca)",
        "graph_written": "graf -> {path} ({n} nodes)",
        "live_utxos": "{n} UTXOs vius en {w} carteres",
        "h_check": "per cartera: saldo exportat vs UTXOs vius trobats",
        "check_head": "cartera | txs | outputs | vius | BTC vius | BTC export",
        "check_diff": "  ^ no coincideix: l'export pot ser antic (exporta de"
                      " nou amb Sparrow sincronitzat) o és un bug de"
                      " labeltrail",
        "check_none": "{w}: sense outputs (no és un export de Sparrow),"
                      " omès",
        "report_written": "informe -> {path}",
        "no_dot": "avís: sense Graphviz (dot) no hi ha grafs, només text",
        "seen": "(ja vist)",
        "external": "extern",
        "cut_depth": "... aturat per profunditat ({n})",
        "cut_nodes": "... aturat per nombre de nodes ({n})",
        "inputs": "entrades ({n}):",
        "no_label": "(sense etiqueta)",
        "prev": "← anterior",
        "next": "següent →",
        "index": "índex",
        "index_title": "Índex",
        "text_tree": "arbre en text",
        "lg_entry": "entrada (rebut de fora)",
        "lg_own_labeled": "propi amb etiqueta",
        "lg_own": "propi",
        "th_wallet": "cartera",
        "th_label": "etiqueta",
        "th_entries": "entrades",
        "mv_path": "RUTA",
        "mv_file": "FITXER",
        "h_lang": "idioma dels missatges i de l'informe: en, es, ca"
                  " (per defecte: $LABELTRAIL_LANG o en)",
        "h_labels": "fitxer o directori (repetible; per defecte: .)",
        "h_server": "servidor Electrum host:port"
                    " (per defecte: $LABELTRAIL_SERVER o 127.0.0.1:50001)",
        "h_ssl": "connectar amb TLS",
        "h_insecure": "TLS sense verificar el certificat; n'imprimeix el SHA-256",
        "h_fingerprint": "SHA-256 del certificat del servidor (Fulcrum"
                         " autosignat); implica TLS. Per defecte:"
                         " $LABELTRAIL_FINGERPRINT",
        "fp_hint": "certificat sense verificar; per fixar-lo:"
                   " --fingerprint {fp}",
        "fp_mismatch": "el certificat de {server} no coincideix amb"
                       " --fingerprint (és {fp})",
        "h_max_depth": "profunditat màxima del recorregut (per defecte: 15)",
        "h_max_nodes": "per UTXO a report, total a trace (per defecte: 300)",
        "h_all": "continuar pujant també per l'extern",
        "h_merge": "ajunta-ho tot en un únic BIP-329",
        "h_out": "fitxer de sortida",
        "h_quiet": "no llistar cada conflicte",
        "h_find": "cerca etiquetes per text",
        "h_text": "text a cercar (sense distingir majúscules)",
        "h_trace": "rastreja l'origen d'UTXOs",
        "forward": "Seguir despeses confirmades des d’una adreça",
        "no_receipts": "Sense ingressos confirmats fins a la data final",
        "window": "Dates de bloc UTC inclusives",
        "possible": "Possibles consolidacions",
        "warn": "Les branques no proven titularitat ni canvi.",
        "cut": "Incomplet: límit o historial no disponible",
        "time_cut": ("Cobertura parcial: les marques de temps dels blocs poden retrocedir. "
                     "Ometre ingressos o despeses posteriors a --until pot amagar transaccions "
                     "descendents amb data dins de l’interval."),
        "live": "Sense despesa confirmada",
        "later": "Gastat després de l’interval",
        "invalid": "Revisa dates, adreça i límits",
        "history_limit": "Historial d’adreça massa gran",
        "bad_history": "Historial d’adreça mal format",
        "api": "URL base de l’API de Mempool en lloc d’Electrum",
        "h_dot": "a més escriu el graf en Graphviz (.dot)",
        "h_refs": "txid:vout, txid o adreça",
        "h_report": "tots els UTXOs vius en un HTML",
        "h_no_graph": "només text, sense Graphviz",
    },
}


def set_lang(lang):
    global LANG
    if lang not in LANGS:
        raise ValueError(f"unsupported language: {lang}")
    LANG = lang


def t(key, **kw):
    """Message `key` in the current language, formatted with `kw`."""
    s = MSG[LANG].get(key, MSG["en"][key])
    return s.format(**kw) if kw else s

# ------------------------------------------------------------- reading


def wallet_name(path):
    base = re.sub(r"\.(jsonl|json)$", "", os.path.basename(path))
    return re.sub(r"-labels$", "", base)


def expand(paths, skip=()):
    skip = {os.path.abspath(s) for s in skip}
    files = []
    for p in paths:
        if os.path.isdir(p):
            for n in sorted(os.listdir(p)):
                full = os.path.join(p, n)
                if n.endswith((".jsonl", ".json")) and \
                        os.path.abspath(full) not in skip:
                    files.append(full)
        else:
            files.append(p)
    if not files:
        sys.exit(t("no_files"))
    return files


def from_electrum(data):
    recs = []
    for ref, label in data.items():
        if not isinstance(label, str) or not label:
            continue
        if HEX64.match(ref):
            recs.append({"type": "tx", "ref": ref.lower(), "label": label})
        elif OUTREF.match(ref):
            recs.append({"type": "output", "ref": ref.lower(),
                         "label": label})
        else:
            recs.append({"type": "addr", "ref": ref, "label": label})
    return recs


def load(path):
    with open(path, encoding="utf-8-sig") as f:
        text = f.read().strip()
    if not text:
        return []
    recs = None
    try:
        data = json.loads(text)
        if isinstance(data, dict) and "type" not in data:
            recs = from_electrum(data)
    except json.JSONDecodeError:
        pass
    if recs is None:
        recs = []
        for n, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError as e:
                sys.exit(t("bad_json", path=path, n=n, err=e))
            if not isinstance(r, dict) or r.get("type") not in KEYS \
                    or "ref" not in r:
                print(t("no_type_ref", path=path, n=n), file=sys.stderr)
                continue
            if r.get("label") is None:
                r.pop("label", None)
            recs.append(r)
    w = wallet_name(path)
    # Address of each output, resolved inside this file: (origin, keypath)
    # is only unique within one wallet. Watch-only wallets without a real
    # fingerprint, or two wallets on the same keys, share it across files.
    by_path = {(r.get("origin"), r.get("keypath")): r["ref"]
               for r in recs if r["type"] == "addr" and r.get("keypath")}
    for r in recs:
        r["_wallet"] = w
        if r["type"] == "output" and r.get("keypath"):
            a = by_path.get((r.get("origin"), r["keypath"]))
            if a:
                r["_addr"] = a
    return recs


def merge(paths, quiet=False, skip=()):
    """Merge by (type, ref). Returns (records, conflicts)."""
    out, conflicts = {}, 0
    for p in expand(paths, skip):
        for r in load(p):
            k = (r["type"], r["ref"])
            w = r.pop("_wallet")
            if k not in out:
                out[k] = dict(r, _wallets=[w])
                continue
            cur = out[k]
            if w not in cur["_wallets"]:
                cur["_wallets"].append(w)
            a, b = cur.get("label", ""), r.get("label", "")
            # a label that is itself a merge ("x / y") adds only its new parts
            have = a.split(" / ") if a else []
            new = [x for x in dict.fromkeys(b.split(" / "))
                   if x and x not in have]
            if new:
                if a:
                    conflicts += 1
                    if not quiet:
                        print(t("conflict", typ=k[0], ref=k[1], a=a, b=b),
                              file=sys.stderr)
                cur["label"] = " / ".join(have + new)
            for f, v in r.items():
                if f != "label" and f not in cur:
                    cur[f] = v
    return list(out.values()), conflicts


def index(recs):
    ix = {t: {} for t in KEYS}
    for r in recs:
        if r.get("label"):
            ix[r["type"]][r["ref"]] = r
    return ix

# ------------------------------------------------------------ electrum


class Electrum:
    def __init__(self, server, use_ssl, insecure, fingerprint=None):
        host, port = server.rsplit(":", 1)
        s = socket.create_connection((host, int(port)), timeout=60)
        if use_ssl or insecure or fingerprint:
            ctx = ssl.create_default_context()
            if insecure or fingerprint:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            s = ctx.wrap_socket(s, server_hostname=host)
            fp = hashlib.sha256(s.getpeercert(binary_form=True)).hexdigest()
            if fingerprint:
                if fp != fingerprint.replace(":", "").lower():
                    sys.exit(t("fp_mismatch", server=server, fp=fp))
            elif insecure:
                print(t("fp_hint", fp=fp), file=sys.stderr)
        self.f = s.makefile("rwb")
        self.i = 0
        self.call("server.version", ["labeltrail", "1.4"])

    def call(self, method, params):
        self.i += 1
        msg = {"jsonrpc": "2.0", "id": self.i,
               "method": method, "params": params}
        self.f.write(json.dumps(msg).encode() + b"\n")
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise RuntimeError(t("server_closed"))
            resp = json.loads(line)
            if resp.get("id") == self.i:
                break
        if resp.get("error"):
            raise RuntimeError(f"{method}: {resp['error']}")
        return resp["result"]

    def call_many(self, method, params_list, chunk=100):
        """Pipelining: send `chunk` requests at a time, then read replies."""
        results = []
        for k in range(0, len(params_list), chunk):
            ids = {}
            for params in params_list[k:k + chunk]:
                self.i += 1
                ids[self.i] = len(ids)
                msg = {"jsonrpc": "2.0", "id": self.i,
                       "method": method, "params": params}
                self.f.write(json.dumps(msg).encode() + b"\n")
            self.f.flush()
            got = [None] * len(ids)
            pending = len(ids)
            while pending:
                line = self.f.readline()
                if not line:
                    raise RuntimeError(t("server_closed"))
                resp = json.loads(line)
                if resp.get("id") not in ids:
                    continue
                if resp.get("error"):
                    raise RuntimeError(f"{method}: {resp['error']}")
                got[ids[resp["id"]]] = resp["result"]
                pending -= 1
            results += got
        return results

# ------------------------------------------------------------ tx decode


def decode_tx(hexstr):
    b = bytes.fromhex(hexstr)
    i = 0

    def take(size):
        nonlocal i
        end = i + size
        if end > len(b):
            raise ValueError("Truncated transaction")
        data = b[i:end]
        i = end
        return data

    def compact_size():
        marker = take(1)[0]
        if marker < 0xfd:
            return marker
        width, minimum = {0xfd: (2, 0xfd), 0xfe: (4, 0x10000), 0xff: (8, 0x100000000)}[marker]
        size = int.from_bytes(take(width), "little")
        if size < minimum:
            raise ValueError("Noncanonical CompactSize in transaction")
        return size

    take(4)  # version
    n = compact_size()
    segwit = n == 0
    if segwit:
        if take(1) != b"\x01":
            raise ValueError("Invalid transaction witness flag")
        n = compact_size()
        if not n:
            raise ValueError("Transaction has no inputs")
    ins = []
    for _ in range(n):
        txid = take(32)[::-1].hex()
        vout = int.from_bytes(take(4), "little")
        take(compact_size())  # scriptSig
        take(4)  # sequence
        ins.append((txid, vout))
    n = compact_size()
    if not n:
        raise ValueError("Transaction has no outputs")
    outs = []
    for _ in range(n):
        val = int.from_bytes(take(8), "little")
        outs.append((val, take(compact_size())))
    if segwit:
        has_witness = False
        for _ in ins:
            items = compact_size()
            has_witness |= items > 0
            for _ in range(items):
                take(compact_size())
        if not has_witness:
            raise ValueError("Superfluous transaction witness")
    take(4)  # locktime
    if i != len(b):
        raise ValueError("Trailing bytes in transaction")
    coinbase = len(ins) == 1 and ins[0][0] == "0" * 64
    return ins, outs, coinbase

# ------------------------------------------------- script <-> address

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def dsha(b):
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def b58check(payload):
    data = payload + dsha(payload)[:4]
    n, s = int.from_bytes(data, "big"), ""
    while n:
        n, r = divmod(n, 58)
        s = B58[r] + s
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + s


def b58decode(s):
    n = 0
    for c in s:
        n = n * 58 + B58.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    raw = b"\0" * (len(s) - len(s.lstrip("1"))) + raw
    payload, chk = raw[:-4], raw[-4:]
    if dsha(payload)[:4] != chk:
        raise ValueError(t("bad_b58", s=s))
    return payload


def _polymod(values):
    gen = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1ffffff) << 5 ^ v
        for k in range(5):
            chk ^= gen[k] if (top >> k) & 1 else 0
    return chk


def _hrp_expand(hrp):
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def segwit_addr(ver, prog, hrp="bc"):
    acc, bits, data = 0, 0, [ver]
    for x in prog:
        acc = (acc << 8) | x
        bits += 8
        while bits >= 5:
            bits -= 5
            data.append((acc >> bits) & 31)
    if bits:
        data.append((acc << (5 - bits)) & 31)
    const = 1 if ver == 0 else 0x2bc830a3
    pm = _polymod(_hrp_expand(hrp) + data + [0] * 6) ^ const
    data += [(pm >> 5 * (5 - k)) & 31 for k in range(6)]
    return hrp + "1" + "".join(B32[d] for d in data)


def segwit_decode(addr):
    addr = addr.lower()
    hrp, _, rest = addr.rpartition("1")
    data = [B32.index(c) for c in rest]
    ver = data[0]
    const = 1 if ver == 0 else 0x2bc830a3
    if _polymod(_hrp_expand(hrp) + data) != const:
        raise ValueError(t("bad_bech32", s=addr))
    acc, bits, prog = 0, 0, []
    for v in data[1:-6]:
        acc = (acc << 5) | v
        bits += 5
        if bits >= 8:
            bits -= 8
            prog.append((acc >> bits) & 0xff)
    return ver, bytes(prog)


def script_addr(s):
    if len(s) == 25 and s[:3] == b"\x76\xa9\x14" and s[23:] == b"\x88\xac":
        return b58check(b"\x00" + s[3:23])
    if len(s) == 23 and s[:2] == b"\xa9\x14" and s[22] == 0x87:
        return b58check(b"\x05" + s[2:22])
    if len(s) in (22, 34) and s[0] == 0 and s[1] == len(s) - 2:
        return segwit_addr(0, s[2:])
    if len(s) == 34 and s[0] == 0x51 and s[1] == 32:
        return segwit_addr(1, s[2:])
    return None


def addr_script(addr):
    if addr.lower().startswith("bc1"):
        ver, prog = segwit_decode(addr)
        op = 0 if ver == 0 else 0x50 + ver
        return bytes([op, len(prog)]) + prog
    p = b58decode(addr)
    if p[0] == 0:
        return b"\x76\xa9\x14" + p[1:] + b"\x88\xac"
    if p[0] == 5:
        return b"\xa9\x14" + p[1:] + b"\x87"
    raise ValueError(t("bad_addr", s=addr))


def scripthash(script):
    return hashlib.sha256(script).digest()[::-1].hex()

# --------------------------------------------------------------- trace


class Tracer:
    """Walks backwards from UTXOs.

    "Own" = an output or address that shows up in some export (Sparrow
    exports every output and address, labeled or not). The walk goes up
    through own outputs and stops at external ones: that is where the
    coins entered your wallets.
    """

    def __init__(self, el, recs, max_depth, max_nodes, follow_labeled):
        self.el = el
        self.ix = index(recs)
        self.own_out, self.own_addr = ownership(recs)
        self.max_depth, self.max_nodes = max_depth, max_nodes
        self.follow = follow_labeled
        self.cache = {}
        self.reset()

    def reset(self):
        self.seen, self.nodes, self.edges = set(), {}, []
        self.starts, self.lines = [], []

    def tx(self, txid):
        if txid not in self.cache:
            self.cache[txid] = decode_tx(
                self.el.call("blockchain.transaction.get", [txid]))
        return self.cache[txid]

    def prefetch(self, txids):
        need = [t for t in dict.fromkeys(txids) if t not in self.cache]
        for t, raw in zip(need, self.el.call_many(
                "blockchain.transaction.get", [[t] for t in need])):
            self.cache[t] = decode_tx(raw)

    def resolve(self, ref):
        """txid:vout | txid | address -> list of txid:vout."""
        if OUTREF.match(ref):
            return [ref.lower()]
        if HEX64.match(ref):
            _, outs, _ = self.tx(ref.lower())
            return [f"{ref.lower()}:{i}" for i in range(len(outs))]
        sh = scripthash(addr_script(ref))
        utxos = self.el.call("blockchain.scripthash.listunspent", [sh])
        if not utxos:
            print(t("no_utxos", ref=ref), file=sys.stderr)
        return [f"{u['tx_hash']}:{u['tx_pos']}" for u in utxos]

    def info(self, ref):
        txid, vout = ref.split(":")
        ins, outs, coinbase = self.tx(txid)
        val, spk = outs[int(vout)]
        addr = script_addr(spk)
        found = []
        for typ, key in (("output", ref), ("addr", addr), ("tx", txid)):
            r = self.ix[typ].get(key) if key else None
            if r:
                found.append((typ, r["label"], r.get("_wallets", [])))
        wallets = self.own_out.get(ref) or self.own_addr.get(addr)
        return {"val": val, "addr": addr, "found": found, "ins": ins,
                "coinbase": coinbase, "own": wallets or [],
                "entry": False}

    def emit(self, depth, text):
        self.lines.append("  " * depth + text)

    def walk(self, ref, depth):
        if ref in self.seen:
            self.emit(depth, f"{ref} {t('seen')}")
            return
        self.seen.add(ref)
        n = self.info(ref)
        self.nodes[ref] = n
        who = (f"  <{', '.join(n['own'])}>" if n["own"]
               else f"  <{t('external')}>")
        self.emit(depth, f"{ref}  {n['val'] / 1e8:.8f} BTC"
                         f"  {n['addr'] or '?'}{who}")
        for typ, label, wallets in n["found"]:
            self.emit(depth + 1, f"[{typ}] {label}  ({', '.join(wallets)})")
        if n["coinbase"]:
            self.emit(depth + 1, "coinbase")
            return
        if depth > 0 and not n["own"] and not self.follow:
            return
        if depth >= self.max_depth:
            self.emit(depth + 1, t("cut_depth", n=self.max_depth))
            return
        self.prefetch(tx for tx, _ in n["ins"])
        self.emit(depth + 1, t("inputs", n=len(n["ins"])))
        for ptx, pvout in n["ins"]:
            if len(self.nodes) >= self.max_nodes:
                self.emit(depth + 1, t("cut_nodes", n=self.max_nodes))
                return
            pref = f"{ptx}:{pvout}"
            self.edges.append((pref, ref))
            self.walk(pref, depth + 1)
            if not self.nodes[pref]["own"]:
                n["entry"] = True

    def run(self, refs):
        for r in refs:
            for start in self.resolve(r):
                if len(self.nodes) >= self.max_nodes:
                    self.emit(0, t("cut_nodes", n=self.max_nodes))
                    return
                self.starts.append(start)
                self.walk(start, 0)
                self.lines.append("")

    def entries(self):
        """Own nodes that received from outside (or coinbase)."""
        return [(ref, n) for ref, n in self.nodes.items()
                if n["own"] and (n["entry"] or n["coinbase"])]

    def dot(self):
        def q(s):
            return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'

        def ql(s):
            return q(s)[:-1].replace("\n", "\\l") + '\\l"'

        lines = ["digraph utxo {", "  rankdir=LR;",
                 ('  node [shape=box, style="rounded,filled",'
                  ' fontname="monospace", fontsize=10];')]
        for ref, n in self.nodes.items():
            txid, vout = ref.split(":")
            text = [f"{txid[:8]}…{txid[-4:]}:{vout}",
                    f"{n['val'] / 1e8:.8f} BTC"]
            if n["addr"]:
                text.append(n["addr"][:12] + "…" + n["addr"][-6:])
            text.append(f"<{', '.join(n['own'])}>" if n["own"]
                        else f"<{t('external')}>")
            for typ, label, _ in n["found"]:
                text.append(f"[{typ}] {label}")
            if n["coinbase"]:
                text.append("coinbase")
            color = ("lightblue" if ref in self.starts else
                     "gold" if n["entry"] else
                     "palegreen" if n["found"] and n["own"] else
                     "white" if n["own"] else "lightgrey")
            lines.append(f"  {q(ref)} [label={ql(chr(10).join(text))},"
                         f" fillcolor={color}];")
        for a, b in dict.fromkeys(self.edges):
            lines.append(f"  {q(a)} -> {q(b)};")
        lines.append("}")
        return "\n".join(lines) + "\n"

# -------------------------------------------------------------- report


def ownership(recs):
    """Outputs and addresses that appear in the exports -> wallets."""
    own_out, own_addr = {}, {}
    for r in recs:
        if r["type"] == "output":
            own_out[r["ref"]] = r.get("_wallets", [])
        elif r["type"] == "addr":
            own_addr[r["ref"]] = r.get("_wallets", [])
    return own_out, own_addr


def find_utxos(el, recs):
    """Live UTXOs on every address the exports know about.

    Every addr record is asked, not only the addresses of the exported
    outputs: coins the exports do not list (Electrum files have no
    outputs; coins received after a Sparrow export) still show up, with
    the label of their address. Outputs whose address is not among the
    addr records (resolved per file in load) get it from the transaction.
    """
    addr_recs = {}
    for r in recs:
        if r["type"] != "addr":
            continue
        try:
            addr_script(r["ref"])
        except (ValueError, IndexError):
            # Electrum files also label things that are not addresses
            continue
        addr_recs[r["ref"]] = r
    outs = {r["ref"]: r for r in recs if r["type"] == "output"}
    addrs = list(addr_recs)
    wallets_of = {a: r.get("_wallets") for a, r in addr_recs.items()}
    missing = [ref for ref, r in outs.items()
               if r.get("_addr") not in addr_recs]
    if missing:
        txids = list(dict.fromkeys(m.split(":")[0] for m in missing))
        raws = dict(zip(txids, el.call_many(
            "blockchain.transaction.get", [[t] for t in txids])))
        for m in missing:
            txid, vout = m.split(":")
            _, o, _ = decode_tx(raws[txid])
            a = script_addr(o[int(vout)][1])
            if a:
                addrs.append(a)
                wallets_of.setdefault(a, outs[m].get("_wallets"))
    addrs = list(dict.fromkeys(addrs))
    res = el.call_many("blockchain.scripthash.listunspent",
                       [[scripthash(addr_script(a))] for a in addrs])
    utxos = {}
    for a, us in zip(addrs, res):
        for u in us:
            ref = f"{u['tx_hash']}:{u['tx_pos']}"
            if ref in outs:
                utxos[ref] = outs[ref]
            elif ref not in utxos:
                ar = addr_recs.get(a, {})
                r = {"type": "output", "ref": ref, "value": u.get("value"),
                     "_wallets": wallets_of.get(a) or ["?"]}
                if ar.get("label"):
                    r["label"] = ar["label"]
                utxos[ref] = r
    utxos = list(utxos.values())
    utxos.sort(key=lambda r: (r["_wallets"][0], -(r.get("value") or 0)))
    return utxos


def wallet_check(el, paths):
    """Per export file: balance according to the export (sum of its tx
    `value`) against what find_utxos finds live."""
    rows = []
    for p in expand(paths):
        recs = load(p)
        w = wallet_name(p)
        outs = [r for r in recs if r["type"] == "output"]
        if not outs:
            rows.append((w, None))
            continue
        for r in recs:
            r["_wallets"] = [r.pop("_wallet")]
        bal = sum(r.get("value") or 0 for r in recs if r["type"] == "tx")
        live = find_utxos(el, recs)
        live_sat = sum(r.get("value") or 0 for r in live)
        txs = sum(1 for r in recs if r["type"] == "tx")
        rows.append((w, (txs, len(outs), len(live), live_sat, bal)))
    return rows


def esc(s):
    return html.escape(str(s), quote=True)


def svg_of(dot_src):
    if not shutil.which("dot"):
        return None
    p = subprocess.run(["dot", "-Tsvg"], input=dot_src.encode(),
                       capture_output=True, check=False)
    if p.returncode:
        return None
    svg = p.stdout.decode()
    return svg[svg.find("<svg"):]


CSS = """
body{font:14px system-ui,sans-serif;margin:2em;color:#222}
table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #ddd;padding:4px 8px;text-align:left;
vertical-align:top}
td.n{text-align:right;font-family:monospace}
code,pre{font-family:monospace;font-size:12px}
section{border-top:3px solid #333;margin-top:3em;padding-top:1em}
nav a{margin-right:1em}
.graph{overflow:auto;border:1px solid #ddd;padding:4px}
.legend span{padding:2px 6px;margin-right:6px;border:1px solid #999}
"""


def report(tr, utxos, out, nodot=False):
    rows, sections = [], []
    total = 0
    per_wallet = {}
    have_dot = shutil.which("dot") and not nodot
    for i, r in enumerate(utxos, 1):
        ref = r["ref"]
        tr.reset()
        tr.run([ref])
        n = tr.nodes[ref]
        total += n["val"]
        w = ", ".join(r["_wallets"])
        per_wallet[w] = per_wallet.get(w, 0) + n["val"]
        label = r.get("label") or ""
        ents = tr.entries()
        ent_txt = "<br>".join(
            esc(f"{e[0][:8]}… " + ("; ".join(lb for _, lb, _ in e[1]["found"])
                                    or t("no_label")))
            for e in ents) or "—"
        frozen = " ❄" if r.get("spendable") is False else ""
        rows.append(
            f"<tr><td><a href='#u{i}'>{i}</a></td><td>{esc(w)}</td>"
            f"<td><code>{esc(ref[:12])}…:{esc(ref.split(':')[1])}</code></td>"
            f"<td class=n>{n['val'] / 1e8:.8f}{frozen}</td>"
            f"<td>{esc(label)}</td><td>{ent_txt}</td></tr>")
        graph = svg_of(tr.dot()) if have_dot else None
        prev = f"<a href='#u{i - 1}'>{t('prev')}</a>" if i > 1 else ""
        nxt = (f"<a href='#u{i + 1}'>{t('next')}</a>"
               if i < len(utxos) else "")
        body = (f"<div class=graph>{graph}</div>" if graph else "")
        sections.append(
            f"<section id='u{i}'><nav><a href='#top'>{t('index')}</a>"
            f"{prev}{nxt}</nav>"
            f"<h2>{i}. {esc(w)} — {n['val'] / 1e8:.8f} BTC{frozen}</h2>"
            f"<p><code>{esc(ref)}</code><br>{esc(n['addr'] or '')}"
            f"<br>{esc(label)}</p>{body}"
            f"<details{'' if graph else ' open'}><summary>{t('text_tree')}"
            f"</summary><pre>{esc(chr(10).join(tr.lines))}</pre></details>"
            f"</section>")
    wallets = "".join(
        f"<tr><td>{esc(w)}</td><td class=n>{v / 1e8:.8f}</td></tr>"
        for w, v in sorted(per_wallet.items(), key=lambda x: -x[1]))
    legend = (f"<p class=legend><span style='background:lightblue'>UTXO"
              f"</span><span style='background:gold'>{t('lg_entry')}</span>"
              f"<span style='background:palegreen'>{t('lg_own_labeled')}"
              f"</span><span>{t('lg_own')}</span><span style='background:"
              f"lightgrey'>{t('external')}</span></p>")
    doc = (f"<!doctype html><html lang={LANG}><head><meta charset=utf-8>"
           f"<title>UTXOs</title><style>{CSS}</style></head><body id=top>"
           f"<h1>{len(utxos)} UTXOs — {total / 1e8:.8f} BTC</h1>"
           f"<table>{wallets}</table>{legend}"
           f"<h2>{t('index_title')}</h2><table><tr><th>#</th>"
           f"<th>{t('th_wallet')}</th><th>UTXO</th><th>BTC</th>"
           f"<th>{t('th_label')}</th><th>{t('th_entries')}</th></tr>"
           f"{''.join(rows)}</table>{''.join(sections)}</body></html>")
    with open(out, "w", encoding="utf-8") as f:
        f.write(doc)
    if not have_dot and not nodot:
        print(t("no_dot"), file=sys.stderr)

# ----------------------------------------------------------------- cli


def write_bip329(recs, path):
    with open(path, "w", encoding="utf-8") as f:
        for r in recs:
            r = {k: v for k, v in r.items() if not k.startswith("_")}
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def pick_lang(argv):
    """--lang from argv (anywhere) or $LABELTRAIL_LANG; English by default.

    Resolved before building the parser so that --help is translated too.
    """
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--lang", choices=LANGS)
    a, _ = pre.parse_known_args(argv)
    lang = a.lang or os.environ.get("LABELTRAIL_LANG") or "en"
    if lang not in LANGS:
        sys.exit(t("bad_lang", lang=lang))
    return lang


FORWARD_ERRORS = (OSError, RuntimeError, HTTPException, ValueError, TypeError,
                  KeyError, IndexError, OverflowError, AttributeError)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch_json(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=20) as response:
        return json.load(response)


def api_history(base, addr):
    path = f"{base.rstrip('/')}/address/{addr}/txs"
    url, rows, seen = path, [], set()
    while True:
        page = fetch_json(url)
        if not isinstance(page, list):
            raise TypeError(t("bad_history"))
        if any(type(tx["status"]["confirmed"]) is not bool for tx in page):
            raise ValueError(t("bad_history"))
        confirmed = [tx for tx in page if tx["status"]["confirmed"]]
        for tx in confirmed:
            ident = tx["txid"]
            if len(rows) >= 2000:
                raise ValueError(t("history_limit"))
            if not HEX64.fullmatch(ident) or ident in seen:
                raise ValueError(t("bad_history"))
            seen.add(ident)
            if not isinstance(tx["vin"], list) or not isinstance(tx["vout"], list) or not tx["vout"]:
                raise ValueError(t("bad_history"))
            ins = [(v["txid"], v["vout"]) for v in tx["vin"]]
            if any(not HEX64.fullmatch(prev) or type(n) is not int or not 0 <= n <= 0xffffffff
                   for prev, n in ins):
                raise ValueError(t("bad_history"))
            if any(type(v["value"]) is not int or v["value"] < 0 for v in tx["vout"]):
                raise ValueError(t("bad_history"))
            outs = [(v["value"], script_addr(bytes.fromhex(v["scriptpubkey"])))
                    for v in tx["vout"]]
            if type(tx["status"]["block_time"]) is not int:
                raise ValueError(t("bad_history"))
            rows.append((ident, block_day(tx["status"]["block_time"]), ins, outs))
        if len(confirmed) < 25:
            return rows
        url = path + "/chain/" + confirmed[-1]["txid"]


def block_day(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.UTC).date()


def electrum_history(tr, addr):
    rows = tr.el.call("blockchain.scripthash.get_history", [scripthash(addr_script(addr))])
    if not isinstance(rows, list):
        raise TypeError(t("bad_history"))
    if len(rows) > 2000:
        raise ValueError(t("history_limit"))
    if any(type(r["height"]) is not int for r in rows):
        raise ValueError(t("bad_history"))
    confirmed = [(r["tx_hash"], r["height"]) for r in rows if r["height"] > 0]
    if any(not HEX64.fullmatch(tx) for tx, _ in confirmed):
        raise ValueError(t("bad_history"))
    tr.prefetch([tx for tx, _ in confirmed])
    dates = {}
    result = []
    for tx, height in confirmed:
        if height not in dates:
            raw = bytes.fromhex(tr.el.call("blockchain.block.header", [height]))
            if len(raw) != 80:
                raise ValueError(t("bad_history"))
            dates[height] = block_day(int.from_bytes(raw[68:72], "little"))
        ins, outs, _ = tr.tx(tx)
        result.append((tx, dates[height], ins, [(v, script_addr(sc)) for v, sc in outs]))
    tr.cache.clear()
    return result


def forward(a):
    addr = script_addr(addr_script(a.address))
    if (not addr or a.address not in (addr, addr.upper() if addr.startswith("bc1") else addr)
            or a.since > a.until or a.max_depth < 0 or a.max_nodes < 1):
        raise ValueError(t("invalid"))
    records = merge(a.labels, quiet=True)[0] if a.labels else []
    ix = index(records)
    if a.mempool is not None:
        url = urlsplit(a.mempool)
        if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment:
            raise ValueError(t("invalid"))
    else:
        el = Electrum(a.server, a.ssl, a.insecure, a.fingerprint)
        tr = Tracer(el, [], a.max_depth, a.max_nodes, True)

    @lru_cache(maxsize=128)
    def history(address):
        try:
            if a.mempool:
                return api_history(a.mempool, address)
            return electrum_history(tr, address)
        except FORWARD_ERRORS as e:
            if a.mempool is None:
                tr.cache.clear()
            if address == addr:
                raise
            print(str(e) or t("cut"), file=sys.stderr)
            return []

    nodes, edges, hits = {}, {}, {}
    queue = deque()
    partial = False
    time_pruned = False

    def add(row, depth, root=False):
        nonlocal partial
        tx, day, ins, outs = row
        added = []
        for i, (value, address) in enumerate(outs):
            if root and address != addr:
                continue
            ref = f"{tx}:{i}"
            if ref not in nodes:
                if len(nodes) >= a.max_nodes:
                    partial = True
                    break
                nodes[ref] = (day, value, address, len(ins), len(outs))
                queue.append((ref, depth))
            added.append(ref)
        return added

    for row in sorted(history(addr), key=lambda r: r[1], reverse=True):
        if row[1] <= a.until:
            add(row, 0, True)
        elif any(address == addr for _, address in row[3]):
            time_pruned = True
    if not nodes:
        raise ValueError(t("no_receipts") + (f". {t('time_cut')}" if time_pruned else ""))
    status = {}
    while queue:
        ref, depth = queue.popleft()
        address = nodes[ref][2]
        if not address or depth >= a.max_depth:
            partial = True
            status[ref] = t("cut") if address else "N/A"
            continue
        tx, n = ref.split(":")
        rows = history(address)
        if not any(row[0] == tx for row in rows):
            partial = True
            status[ref] = t("cut")
            continue
        for row in rows:
            child, day, ins, outs = row
            if (tx, int(n)) not in ins:
                continue
            if day > a.until:
                time_pruned = True
                status[ref] = f"{t('later')}: {day} · {child}"
                break
            edges[ref] = add(row, depth + 1)
            if not edges[ref]:
                status[ref] = t("cut")
            if day >= a.since and len(ins) > len(outs):
                hits[child] = (day, len(ins), len(outs), ref)
            break
        else:
            status[ref] = t("live")

    warnings = [t(key) for key, active in (("cut", partial), ("time_cut", time_pruned)) if active]
    page = forward_page(a, addr, nodes, edges, hits, status, warnings, ix)
    with open(a.out, "x", encoding="utf-8",
              opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        f.write(page)
    print(t("report_written", path=os.path.abspath(a.out)))
    print(t("possible"), len(hits))
    for warning in warnings:
        print(warning, file=sys.stderr)


def forward_page(a, addr, nodes, edges, hits, status, warnings, ix):
    parts = ['<!doctype html><meta charset="utf-8">',
             f'<title>{t("forward")}</title><style>{CSS}',
             'article{padding:1em;border-bottom:1px solid #ccc;overflow-wrap:anywhere}',
             'article:target,.candidate{background:#ffdf91}nav{overflow:auto}</style>',
             f'<h1 id="top">{t("forward")}</h1>{esc(addr)}',
             f'<p>{t("window")}: {a.since} → {a.until}. {t("warn")}</p>',
             f'<h2>{t("possible")}: {len(hits)}</h2>']
    parts.extend(f'<p><strong>{esc(warning)}</strong></p>' for warning in warnings)
    for tx, (day, ni, no, parent) in sorted(hits.items(), key=lambda item: item[1]):
        target = edges[parent][0] if edges[parent] else parent
        parts.append(f'<p class="candidate"><a href="#{target}">{day} · {ni} → {no} · {tx}</a></p>')
    dot = ['digraph G { rankdir=LR; node [shape=box style=filled];']
    parents = {}
    for src, targets in edges.items():
        for dst in targets:
            parents.setdefault(dst, []).append(src)
            dot.append(f'"{src}" -> "{dst}";')
    cards = []
    for ref, (day, value, address, ni, no) in nodes.items():
        tx, idx = ref.split(":")
        color = "gold" if tx in hits else "lightblue" if address == addr else "white"
        short = f"{tx[:10]}:{idx}"
        dot.append(f'"{ref}" [URL="#{ref}" fillcolor={color} '
                   f'label="{short}\\n{day} · {ni} → {no}\\n{value} sat"];')
        cards.append(f'<article id="{ref}"><a href="#top">↑</a> {day} · {ni} → {no} · '
                     f'{value} sat<br><code>{ref}</code><br>{esc(address or "N/A")}')
        for kind, key in (("tx", tx), ("output", ref), ("addr", address)):
            if key in ix[kind]:
                cards.append(' · ' + esc(ix[kind][key]["label"]))
        for arrow, links in (("←", parents), ("→", edges)):
            for other in links.get(ref, []):
                cards.append(f'<br>{arrow} <a href="#{other}">{other}</a>')
        cards.append(f'<br>{esc(status.get(ref, ""))}</article>')
    svg = svg_of("\n".join(dot + ["}"])) if nodes and sum(map(len, edges.values())) < 1500 else None
    if svg:
        parts.append(f'<nav>{svg}</nav>')
    return "\n".join(parts + cards)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    set_lang(pick_lang(argv))

    # --lang is accepted before or after the subcommand; SUPPRESS keeps the
    # subparser from overwriting the value with its default.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--lang", choices=LANGS, default=argparse.SUPPRESS,
                        help=t("h_lang"))

    ap = argparse.ArgumentParser(
        description=t("doc"), formatter_class=argparse.RawTextHelpFormatter,
        parents=[common])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def labels_arg(p):
        p.add_argument("-l", "--labels", action="append",
                       metavar=t("mv_path"), help=t("h_labels"))

    def server_args(p, forward=False):
        backend = p.add_mutually_exclusive_group() if forward else p
        if forward:
            backend.add_argument("--mempool", help=t("api"))
        backend.add_argument("-s", "--server",
                       default=os.environ.get("LABELTRAIL_SERVER",
                                              "127.0.0.1:50001"),
                       help=t("h_server"))
        p.add_argument("--ssl", action="store_true", help=t("h_ssl"))
        p.add_argument("--insecure", action="store_true",
                       help=t("h_insecure"))
        p.add_argument("--fingerprint", metavar="SHA256",
                       default=os.environ.get("LABELTRAIL_FINGERPRINT"),
                       help=t("h_fingerprint"))
        p.add_argument("--max-depth", type=int, default=15,
                       help=t("h_max_depth"))
        p.add_argument("--max-nodes", type=int, default=300,
                       help=t("h_max_nodes"))
        if not forward:
            p.add_argument("--all", action="store_true", help=t("h_all"))

    m = sub.add_parser("merge", help=t("h_merge"), parents=[common])
    labels_arg(m)
    m.add_argument("-o", "--out", required=True, help=t("h_out"))
    m.add_argument("-q", "--quiet", action="store_true", help=t("h_quiet"))

    f = sub.add_parser("find", help=t("h_find"), parents=[common])
    labels_arg(f)
    f.add_argument("text", help=t("h_text"))

    tp = sub.add_parser("trace", help=t("h_trace"), parents=[common])
    labels_arg(tp)
    server_args(tp)
    tp.add_argument("--dot", metavar=t("mv_file"), help=t("h_dot"))
    tp.add_argument("refs", nargs="+", metavar="REF", help=t("h_refs"))

    r = sub.add_parser("report", help=t("h_report"), parents=[common])
    labels_arg(r)
    server_args(r)
    r.add_argument("-o", "--out", default="utxos.html", help=t("h_out"))
    r.add_argument("--no-graph", action="store_true", help=t("h_no_graph"))

    c = sub.add_parser("check", help=t("h_check"), parents=[common])
    labels_arg(c)
    server_args(c)

    fw = sub.add_parser("forward", help=t("forward"), parents=[common])
    labels_arg(fw)
    server_args(fw, forward=True)
    fw.add_argument("address")
    fw.add_argument("--since", type=dt.date.fromisoformat, default=dt.date.min,
                    help=t("window"))
    fw.add_argument("--until", type=dt.date.fromisoformat, default=dt.date.max,
                    help=t("window"))
    fw.add_argument("-o", "--out", default="forward.html", help=t("h_out"))

    a = ap.parse_args(argv)
    if a.cmd == "forward":
        try:
            forward(a)
        except FORWARD_ERRORS as e:
            ap.error(str(e) or t("bad_history"))
        return
    paths = a.labels or ["."]

    if a.cmd == "merge":
        recs, conflicts = merge(paths, a.quiet, skip=[a.out])
        write_bip329(recs, a.out)
        out = os.path.abspath(a.out)
        if out.endswith((".jsonl", ".json")) and os.path.dirname(out) in {
                os.path.abspath(p) for p in paths if os.path.isdir(p)}:
            print(t("merge_readback", out=a.out, w=wallet_name(out)),
                  file=sys.stderr)
        print(t("merged", n=len(recs), out=a.out, c=conflicts),
              file=sys.stderr)
        return

    recs, _ = merge(paths, quiet=True)
    if a.cmd == "find":
        needle = a.text.lower()
        for rec in recs:
            if needle in rec.get("label", "").lower():
                print(f"{rec['type']:6} {rec['ref']}  {rec['label']}"
                      f"  ({', '.join(rec['_wallets'])})")
        return

    el = Electrum(a.server, a.ssl, a.insecure, a.fingerprint)
    if a.cmd == "check":
        print(t("check_head"))
        for w, row in wallet_check(el, paths):
            if row is None:
                print(t("check_none", w=w))
                continue
            txs, outs, n, live, bal = row
            print(f"{w} | {txs} | {outs} | {n} | {live / 1e8:.8f}"
                  f" | {bal / 1e8:.8f}")
            if live != bal:
                print(t("check_diff"))
        return

    tr = Tracer(el, recs, a.max_depth, a.max_nodes, a.all)
    if a.cmd == "trace":
        tr.run(a.refs)
        print("\n".join(tr.lines))
        if a.dot:
            with open(a.dot, "w", encoding="utf-8") as fh:
                fh.write(tr.dot())
            print(t("graph_written", path=a.dot, n=len(tr.nodes)),
                  file=sys.stderr)
        return

    utxos = find_utxos(el, recs)
    print(t("live_utxos", n=len(utxos),
            w=len({w for u in utxos for w in u["_wallets"]})),
          file=sys.stderr)
    report(tr, utxos, a.out, a.no_graph)
    print(t("report_written", path=os.path.abspath(a.out)), file=sys.stderr)


if __name__ == "__main__":
    main()
