import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import labeltrail as b

HAL = "f4184fc596403b9d638783cf57adfe4c75c605f6356fbc91338530e9831e9e16"
CB9 = "0437cd7f8525ceed2324359c2d0ba26006d92d856a9c20fa0241106ee5a597c9"

# real segwit chain: TX_P:0 (external) -> TX_Q:0 -> TX_T:0
TX_T = "1775306e7f77d114ff63e06d7cef504f46e358c199234a447a1ff8e125d39849"
TX_Q = "7675c11be6432692d6ca6fad21b664fe6b4e51feb51aaecd549a844edb2bf986"
TX_P = "6d622e41361df6f3aed29dac9f1dd19f19bf57b6afa62c274e73e14702235d14"
ADDR_T = "bc1qm8k33fxhywrfrxrj8ztjgjjqccw0uqfsy8rk5y"
ADDR_Q = "bc1qeuza2h58gkrqdk5sha9etq8n8drjej44fuahka"

VECTORS = {
    "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4":
        "0014751e76e8199196d454941c45d1b3a323f1433bd6",
    "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0":
        "512079be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
    "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2":
        "76a91477bff20c60e522dfaa3350c39b030a5d004e839a88ac",
    "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy":
        "a914b472a266d0bd89c13706a4132ccfb16f7c3b9fcb87",
}


class FakeElectrum:
    """Serves txs from tests/fixtures/<txid>.hex and UTXOs from `unspent`."""

    def __init__(self, unspent=None):
        self.unspent = unspent or {}

    def call(self, method, params):
        if method == "blockchain.scripthash.listunspent":
            return [{"tx_hash": r.split(":")[0], "tx_pos": int(r.split(":")[1]),
                     "value": 300000}
                    for r in self.unspent.get(params[0], [])]
        assert method == "blockchain.transaction.get", method
        with open(os.path.join(HERE, "fixtures", params[0] + ".hex")) as f:
            return f.read().strip()

    def call_many(self, method, params_list):
        return [self.call(method, p) for p in params_list]


def write(d, name, content):
    p = os.path.join(d, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    return p


class TestAddresses(unittest.TestCase):
    def test_roundtrip(self):
        for addr, spk in VECTORS.items():
            self.assertEqual(b.addr_script(addr).hex(), spk)
            self.assertEqual(b.script_addr(bytes.fromhex(spk)), addr)

    def test_bad_checksum(self):
        with self.assertRaises(ValueError):
            b.addr_script("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5")


class TestMerge(unittest.TestCase):
    def test_bip329_and_electrum(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "Fria-labels.jsonl",
                  json.dumps({"type": "tx", "ref": HAL, "label": "a hal"})
                  + "\n" + json.dumps({"type": "output",
                                       "ref": f"{CB9}:0",
                                       "label": "minado"}) + "\n")
            write(d, "electrum_viejo.json",
                  json.dumps({HAL: "p2p", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2":
                              "dir vieja"}))
            write(d, "Otra-labels.jsonl",
                  json.dumps({"type": "tx", "ref": HAL, "label": "a hal"})
                  + "\n")
            with contextlib.redirect_stderr(io.StringIO()):
                recs, conflicts = b.merge([d])
        by = {(r["type"], r["ref"]): r for r in recs}
        self.assertEqual(len(recs), 3)
        self.assertEqual(conflicts, 1)
        tx = by[("tx", HAL)]
        self.assertEqual(tx["label"], "a hal / p2p")
        self.assertEqual(sorted(tx["_wallets"]),
                         ["Fria", "Otra", "electrum_viejo"])
        self.assertIn(("addr", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2"), by)

    def test_merge_output_is_plain_bip329(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "A-labels.jsonl",
                  json.dumps({"type": "tx", "ref": HAL, "label": "x"}) + "\n")
            out = os.path.join(d, "master.jsonl")
            with contextlib.redirect_stderr(io.StringIO()):
                b.main(["merge", "-l", d, "-o", out])
                b.main(["merge", "-l", d, "-o", out])
            with open(out) as f:
                lines = [json.loads(x) for x in f]
        self.assertEqual(lines, [{"type": "tx", "ref": HAL, "label": "x"}])


    def test_merge_output_read_back_keeps_labels(self):
        with tempfile.TemporaryDirectory() as d:
            for w, label in (("A", "kyc"), ("B", "p2p")):
                write(d, f"{w}-labels.jsonl", json.dumps(
                    {"type": "tx", "ref": HAL, "label": label}) + "\n")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                b.main(["merge", "-q", "-l", d,
                        "-o", os.path.join(d, "master.jsonl")])
                recs, conflicts = b.merge([d], quiet=True)
        self.assertIn("master", err.getvalue())
        self.assertEqual([r["label"] for r in recs], ["kyc / p2p"])
        self.assertEqual(conflicts, 1)

    def test_null_label(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "A-labels.jsonl",
                  json.dumps({"type": "tx", "ref": HAL, "label": None})
                  + "\n[1]\n"
                  + json.dumps({"type": "tx", "ref": HAL, "label": "x"})
                  + "\n")
            out = io.StringIO()
            with contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(out):
                b.main(["find", "-l", d, "x"])
        self.assertIn(f"{HAL}  x  (A)", out.getvalue())


class TestTrace(unittest.TestCase):
    def setUp(self):
        b.set_lang("en")

    def test_trace_to_coinbase(self):
        recs = [{"type": "output", "ref": f"{CB9}:0", "label": "minado",
                 "_wallets": ["Fria"]}]
        tr = b.Tracer(FakeElectrum(), recs, 15, 300, False)
        tr.run([f"{HAL}:0", HAL])
        text = "\n".join(tr.lines)
        self.assertIn("[output] minado  (Fria)", text)
        self.assertIn("coinbase", text)
        self.assertEqual(tr.starts, [f"{HAL}:0", f"{HAL}:0", f"{HAL}:1"])
        self.assertEqual(len(tr.nodes), 3)
        dot = tr.dot()
        self.assertIn(f'"{CB9}:0" -> "{HAL}:0";', dot)
        self.assertIn("palegreen", dot)

    def test_report_finds_utxos_and_entries(self):
        tr, page = report_page()
        self.assertEqual([r for r, _ in tr.entries()], [f"{TX_Q}:0"])
        self.assertIn(f"{TX_P}:0", tr.nodes)
        self.assertEqual(tr.nodes[f"{TX_P}:0"]["own"], [])
        self.assertIn("1 UTXOs", page)
        self.assertIn("compra P2P", page)
        self.assertIn("&lt;external&gt;", page)
        self.assertIn("<html lang=en>", page)

    def test_check_compares_export_balance(self):
        origin = "wpkh([aaaaaaaa/84h/0h/0h])"
        recs = [
            {"type": "addr", "ref": ADDR_T, "origin": origin,
             "keypath": "/0/1"},
            {"type": "output", "ref": f"{TX_T}:0", "origin": origin,
             "keypath": "/0/1", "value": 300000},
            {"type": "tx", "ref": TX_T, "value": 300000},
        ]
        el = FakeElectrum(
            {b.scripthash(b.addr_script(ADDR_T)): [f"{TX_T}:0"]})
        with tempfile.TemporaryDirectory() as d:
            write(d, "Fria-labels.jsonl",
                  "".join(json.dumps(r) + "\n" for r in recs))
            write(d, "electrum_vieja.json", json.dumps({TX_T: "x"}))
            rows = dict(b.wallet_check(el, [d]))
        self.assertEqual(rows["Fria"], (1, 1, 1, 300000, 300000))
        self.assertIsNone(rows["electrum_vieja"])

    def test_same_origin_in_two_wallets(self):
        # Two watch-only wallets with a placeholder fingerprint: same origin
        # and keypath, different addresses. Both UTXOs must be found.
        origin = "wpkh([00000000/84h/0h/0h])"

        def export(addr, out):
            return "".join(json.dumps(r) + "\n" for r in [
                {"type": "addr", "ref": addr, "origin": origin,
                 "keypath": "/0/0"},
                {"type": "output", "ref": out, "origin": origin,
                 "keypath": "/0/0", "value": 1}])

        el = FakeElectrum({
            b.scripthash(b.addr_script(ADDR_T)): [f"{TX_T}:0"],
            b.scripthash(b.addr_script(ADDR_Q)): [f"{TX_Q}:0"]})
        with tempfile.TemporaryDirectory() as d:
            write(d, "A-labels.jsonl", export(ADDR_T, f"{TX_T}:0"))
            write(d, "B-labels.jsonl", export(ADDR_Q, f"{TX_Q}:0"))
            merged, _ = b.merge([d], quiet=True)
            out = os.path.join(d, "m.jsonl")
            b.write_bip329(merged, out)
            with open(out) as f:
                self.assertNotIn("_addr", f.read())
        utxos = b.find_utxos(el, merged)
        self.assertEqual(sorted(u["ref"] for u in utxos),
                         sorted([f"{TX_T}:0", f"{TX_Q}:0"]))

    def test_find_utxos_from_electrum_address_labels(self):
        # Electrum file: address labels only, no outputs, plus a junk key
        with tempfile.TemporaryDirectory() as d:
            write(d, "vieja.json", json.dumps(
                {ADDR_T: "bought on an exchange", "not-an-address": "x"}))
            recs, _ = b.merge([d], quiet=True)
        el = FakeElectrum(
            {b.scripthash(b.addr_script(ADDR_T)): [f"{TX_T}:0"]})
        utxos = b.find_utxos(el, recs)
        self.assertEqual(
            [(u["ref"], u["label"], u["value"], u["_wallets"])
             for u in utxos],
            [(f"{TX_T}:0", "bought on an exchange", 300000, ["vieja"])])
        tr = b.Tracer(el, recs, 15, 300, False)
        tr.run([f"{TX_T}:0"])
        self.assertEqual(tr.nodes[f"{TX_T}:0"]["own"], ["vieja"])

    def test_find_utxos_received_after_export(self):
        # Sparrow lists every derived address, but only the outputs it had
        # when the file was written: a coin received later on ADDR_Q must
        # still show up, under the wallet of the address.
        origin = "wpkh([aaaaaaaa/84h/0h/0h])"
        recs = [
            {"type": "addr", "ref": ADDR_T, "origin": origin,
             "keypath": "/0/0"},
            {"type": "addr", "ref": ADDR_Q, "origin": origin,
             "keypath": "/0/1", "label": "gap"},
            {"type": "output", "ref": f"{TX_T}:0", "origin": origin,
             "keypath": "/0/0", "value": 300000},
        ]
        with tempfile.TemporaryDirectory() as d:
            write(d, "Fria-labels.jsonl",
                  "".join(json.dumps(r) + "\n" for r in recs))
            merged, _ = b.merge([d], quiet=True)
        el = FakeElectrum({
            b.scripthash(b.addr_script(ADDR_T)): [f"{TX_T}:0"],
            b.scripthash(b.addr_script(ADDR_Q)): [f"{TX_Q}:0"]})
        utxos = b.find_utxos(el, merged)
        self.assertEqual(
            sorted((u["ref"], u["_wallets"], u.get("label")) for u in utxos),
            sorted([(f"{TX_T}:0", ["Fria"], None),
                    (f"{TX_Q}:0", ["Fria"], "gap")]))

    def test_decode_values(self):
        ins, outs, coinbase = b.decode_tx(FakeElectrum().call(
            "blockchain.transaction.get", [HAL]))
        self.assertEqual(ins, [(CB9, 0)])
        self.assertEqual([v for v, _ in outs], [10 * 10**8, 40 * 10**8])
        self.assertFalse(coinbase)

    def test_decode_rejects_truncated_legacy_and_witness_transactions(self):
        for txid in (HAL, TX_T):
            raw = FakeElectrum().call("blockchain.transaction.get", [txid])
            with self.subTest(txid=txid):
                # Check every byte boundary, including scripts, witness and locktime.
                accepted = []
                for end in range(0, len(raw), 2):
                    try:
                        b.decode_tx(raw[:end])
                    except ValueError:
                        continue
                    accepted.append(end // 2)
                self.assertEqual(accepted, [])
                self.assertTrue(b.decode_tx(raw)[1])

    def test_decode_rejects_malformed_serialization(self):
        legacy = FakeElectrum().call("blockchain.transaction.get", [HAL])
        witness = FakeElectrum().call("blockchain.transaction.get", [TX_T])
        for name, raw in (
                ("truncated CompactSize", legacy[:8] + "fd01"),
                ("noncanonical CompactSize", legacy[:8] + "fd0100" + legacy[10:]),
                ("unknown witness flag", witness[:10] + "03" + witness[12:]),
                ("superfluous witness", legacy[:8] + "0001" + legacy[8:-8] + "00" + legacy[-8:]),
                ("empty input vector", "01000000000000000000"),
                ("empty output vector", "0100000001" + "11" * 36 + "00ffffffff0000000000"),
                ("trailing bytes", legacy + "00")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                b.decode_tx(raw)


class TestI18n(unittest.TestCase):
    def tearDown(self):
        b.set_lang("en")

    def test_catalogs_have_the_same_keys(self):
        for lang in b.LANGS:
            self.assertEqual(set(b.MSG[lang]), set(b.MSG["en"]), lang)

    def test_report_in_spanish_and_catalan(self):
        for lang, words in (("es", ["&lt;externo&gt;", "Índice",
                                    "billetera", "entradas (1):"]),
                            ("ca", ["&lt;extern&gt;", "Índex", "cartera",
                                    "entrades (1):"])):
            b.set_lang(lang)
            _, page = report_page()
            self.assertIn(f"<html lang={lang}>", page)
            for w in words:
                self.assertIn(w, page, lang)

    def test_pick_lang(self):
        env = os.environ.pop("LABELTRAIL_LANG", None)
        try:
            self.assertEqual(b.pick_lang(["find", "x"]), "en")
            self.assertEqual(b.pick_lang(["--lang", "ca", "find", "x"]), "ca")
            self.assertEqual(b.pick_lang(["find", "--lang", "es", "x"]), "es")
            os.environ["LABELTRAIL_LANG"] = "es"
            self.assertEqual(b.pick_lang(["find", "x"]), "es")
            self.assertEqual(b.pick_lang(["--lang", "en", "find", "x"]), "en")
            os.environ["LABELTRAIL_LANG"] = "fr"
            with self.assertRaises(SystemExit) as cm:
                b.pick_lang(["find", "x"])
            self.assertIn("LABELTRAIL_LANG=fr", cm.exception.code)
        finally:
            os.environ.pop("LABELTRAIL_LANG", None)
            if env is not None:
                os.environ["LABELTRAIL_LANG"] = env

    def test_cli_messages_follow_lang(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "A-labels.jsonl",
                  json.dumps({"type": "tx", "ref": HAL, "label": "x"}) + "\n")
            out = os.path.join(d, "master.jsonl")
            for argv, msg in (
                    (["merge", "-l", d, "-o", out], "1 records"),
                    (["merge", "--lang", "es", "-l", d, "-o", out],
                     "1 registros"),
                    (["--lang", "ca", "merge", "-l", d, "-o", out],
                     "1 registres")):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    b.main(argv)
                self.assertIn(msg, err.getvalue(), argv)

    def test_help_is_translated(self):
        for argv, text in ((["--help"], "merge everything"),
                           (["--lang", "es", "--help"], "junta todo"),
                           (["--lang", "ca", "trace", "--help"],
                            "txid:vout, txid o adreça")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    self.assertRaises(SystemExit):
                b.main(argv)
            self.assertIn(text, out.getvalue(), argv)


def report_page():
    """Report for the real segwit chain: TX_T:0 is the only live UTXO."""
    origin = "wpkh([aaaaaaaa/84h/0h/0h])"
    recs = [
        {"type": "addr", "ref": ADDR_T, "origin": origin,
         "keypath": "/0/1"},
        {"type": "addr", "ref": ADDR_Q, "origin": origin,
         "keypath": "/0/0"},
        {"type": "output", "ref": f"{TX_T}:0", "origin": origin,
         "keypath": "/0/1", "value": 1},
        {"type": "output", "ref": f"{TX_Q}:0", "origin": origin,
         "keypath": "/0/0", "label": "compra P2P"},
        {"type": "tx", "ref": TX_Q, "label": "compra a Juan"},
    ]
    with tempfile.TemporaryDirectory() as d:
        write(d, "Fria-labels.jsonl",
              "".join(json.dumps(r) + "\n" for r in recs))
        merged, _ = b.merge([d], quiet=True)
        el = FakeElectrum(
            {b.scripthash(b.addr_script(ADDR_T)): [f"{TX_T}:0"]})
        utxos = b.find_utxos(el, merged)
        assert [u["ref"] for u in utxos] == [f"{TX_T}:0"], utxos
        tr = b.Tracer(el, merged, 15, 300, False)
        out = os.path.join(d, "r.html")
        with contextlib.redirect_stderr(io.StringIO()):
            b.report(tr, utxos, out, nodot=True)
        with open(out, encoding="utf-8") as f:
            return tr, f.read()


if __name__ == "__main__":
    unittest.main()
