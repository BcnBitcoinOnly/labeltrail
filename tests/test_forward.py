import datetime as dt
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import labeltrail as lt

A, B, C = (c * 64 for c in "abc")
X, Y = (lt.segwit_addr(0, bytes([i]) * 20) for i in (1, 2))
DAY = dt.date(2026, 8, 1)


def raw_tx(prev, addr, vout=0):
    script = lt.addr_script(addr)
    return ("0100000001" + bytes.fromhex(prev)[::-1].hex()
            + vout.to_bytes(4, "little").hex() + "00ffffffff01"
            + "0100000000000000" + f"{len(script):02x}" + script.hex() + "00000000")


def electrum_rpc(histories, txs):
    histories = {lt.scripthash(lt.addr_script(addr)): rows for addr, rows in histories.items()}

    def call(method, params):
        if method == "blockchain.scripthash.get_history":
            return [{"tx_hash": tx, "height": 4} for tx in histories[params[0]]]
        if method == "blockchain.block.header":
            return "00" * 80
        assert method == "blockchain.transaction.get", method
        return txs[params[0]]

    el = unittest.mock.Mock()
    el.call.side_effect = call
    el.call_many.side_effect = lambda method, batch: [call(method, p) for p in batch]
    return el


class ForwardTest(unittest.TestCase):
    def test_mempool_ignores_environment_proxy(self):
        request = lt.urllib.request
        with patch.dict("os.environ", {"http_proxy": "http://proxy.example:3128"}, clear=True), \
                patch.object(request.HTTPHandler, "http_open", side_effect=OSError) as http_open, \
                self.assertRaises(OSError):
            lt.fetch_json("http://node.example/api")
        self.assertEqual(http_open.call_args.args[0].host, "node.example")

    def test_spent_and_unspent_same_address(self):
        rows = [(A, DAY, [], [(120, X), (130, X)]),
                (B, DAY, [(A, 1), (C, 0)], [(240, Y)])]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "graph.html"
            with patch.object(lt, "Electrum"), patch.object(
                    lt, "electrum_history", create=True, return_value=rows):
                lt.main(["forward", X, "--since", str(DAY), "--until",
                         str(DAY), "-o", str(out)])
            page = out.read_text()
            self.assertIn(f'id="{A}:0"', page)
            self.assertIn(f'← <a href="#{A}:1"', page)
            self.assertNotIn(f'← <a href="#{A}:0"', page)
            self.assertIn(f'href="#{B}:0"', page)
            self.assertIn("240 sat", page)
            self.assertEqual(page.count('class="candidate"'), 1)

    def test_api_pagination(self):
        def tx(n):
            return {"txid": f"{n:064x}", "status": {"confirmed": True, "block_time": 1},
                    "vin": [], "vout": [{"value": 10, "scriptpubkey": lt.addr_script(X).hex()}]}

        with patch.object(lt, "fetch_json", create=True,
                          side_effect=[[tx(n) for n in range(25)], [tx(25)]]) as get:
            rows = lt.api_history("https://example.org/api", X)
            self.assertEqual(len(rows), 26)
            self.assertTrue(get.call_args.args[0].endswith("/chain/" + tx(24)["txid"]))

    def test_history(self):
        from unittest.mock import Mock
        tr = Mock()
        tr.el.call.side_effect = [[{"tx_hash": A, "height": 4}, {"height": 0}], "00" * 80]
        tr.tx.return_value = ([], [(1, lt.addr_script(X))], False)
        self.assertEqual(lt.electrum_history(tr, X), [(A, dt.date(1970, 1, 1), [], [(1, X)])])

    def test_incomplete_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "x.html"
            with patch.object(lt, "Electrum"), patch.object(
                    lt, "electrum_history", side_effect=[
                        [(A, DAY, [], [(1, X)]), (B, DAY, [(A, 0)], [(1, Y)])], []]):
                lt.main(["forward", X, "-o", str(out)])
            self.assertIn("Incomplete", out.read_text())

    def test_downstream_errors_mark_branch_incomplete(self):
        rows = [(A, DAY, [], [(1, X)]), (B, DAY, [(A, 0)], [(1, Y)])]
        for backend, options in (("electrum_history", []),
                                 ("api_history", ["--mempool", "https://example.org/api"])):
            for error in (KeyError, IndexError, OverflowError, AttributeError,
                          ValueError, TypeError, OSError, RuntimeError):
                with self.subTest(backend=backend, error=error), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "graph.html"
                    with patch.object(lt, "Electrum"), patch.object(lt, "svg_of", return_value=None), \
                            patch.object(lt, backend, side_effect=[rows, error("broken history")]), \
                            redirect_stderr(StringIO()):
                        lt.main(["forward", X, "--lang", "en", "-o", str(out), *options])
                    page = out.read_text()
                    self.assertIn(f'id="{B}:0"', page)
                    self.assertIn("Incomplete", page)
                    self.assertNotIn("No confirmed spend", page)

    def test_root_errors_exit_cleanly(self):
        for backend, options in (("electrum_history", []),
                                 ("api_history", ["--mempool", "https://example.org/api"])):
            for error in (KeyError, IndexError, OverflowError, AttributeError, ValueError):
                with self.subTest(backend=backend, error=error), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "graph.html"
                    stderr = StringIO()
                    with patch.object(lt, "Electrum"), patch.object(
                            lt, backend, side_effect=error("broken history")), \
                            redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
                        lt.main(["forward", X, "-o", str(out), *options])
                    self.assertEqual(exc.exception.code, 2)
                    self.assertIn("broken history", stderr.getvalue())
                    self.assertFalse(out.exists())

    def test_truncated_electrum_root_transaction_aborts_report(self):
        el = electrum_rpc({X: [A]}, {A: raw_tx(C, X)[:-8]})  # missing locktime
        stderr = StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "graph.html"
            with patch.object(lt, "Electrum", return_value=el), \
                    patch.object(lt, "svg_of", return_value=None), redirect_stderr(stderr), \
                    self.assertRaises(SystemExit) as exc:
                lt.main(["forward", X, "--lang", "en", "-o", str(out)])
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("truncated transaction", stderr.getvalue().lower())
            self.assertFalse(out.exists())

    def test_truncated_electrum_downstream_transaction_marks_branch_incomplete(self):
        el = electrum_rpc({X: [A, B], Y: [B, C]},
                          {A: raw_tx("d" * 64, X), B: raw_tx(A, Y), C: raw_tx(B, Y, 1)[:-8]})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "graph.html"
            with patch.object(lt, "Electrum", return_value=el), \
                    patch.object(lt, "svg_of", return_value=None), redirect_stderr(StringIO()):
                lt.main(["forward", X, "--lang", "en", "-o", str(out)])
            page = out.read_text()
        branch = page.split(f'<article id="{B}:0">', 1)[1].split('</article>', 1)[0]
        self.assertIn("Incomplete", branch)
        self.assertNotIn("No confirmed spend", page)

    def test_api_rejects_malformed_input_outpoint(self):
        tx = {"txid": B, "status": {"confirmed": True, "block_time": 1},
              "vin": [{"txid": A, "vout": "0"}],
              "vout": [{"value": 10, "scriptpubkey": lt.addr_script(Y).hex()}]}
        with patch.object(lt, "fetch_json", return_value=[tx]), self.assertRaises(ValueError):
            lt.api_history("https://example.org/api", Y)

    def test_electrum_rejects_non_list_history(self):
        with patch.object(lt, "Electrum") as el:
            el.return_value.call.return_value = {}
            tr = lt.Tracer(el.return_value, [], 15, 300, True)
            with self.assertRaises(TypeError):
                lt.electrum_history(tr, X)

    def test_until_prunes_receipts_with_localized_warning(self):
        later = DAY + dt.timedelta(days=1)
        rows = [(A, DAY, [], [(1, X)]), (B, later, [], [(1, X)])]
        for lang, warning in (("en", "block timestamps can go backward"),
                              ("es", "las marcas de tiempo de los bloques pueden retroceder"),
                              ("ca", "les marques de temps dels blocs poden retrocedir")):
            with self.subTest(lang=lang), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "graph.html"
                stderr = StringIO()
                with patch.object(lt, "Electrum"), patch.object(lt, "svg_of", return_value=None), \
                        patch.object(lt, "electrum_history", return_value=rows), redirect_stderr(stderr):
                    lt.main(["forward", X, "--lang", lang, "--until", str(DAY), "-o", str(out)])
                page = out.read_text()
                self.assertIn(warning, page)
                self.assertIn(warning, stderr.getvalue())
                self.assertNotIn(f'id="{B}:0"', page)

    def test_until_prunes_inverted_spend_branch(self):
        later = DAY + dt.timedelta(days=1)
        z = lt.segwit_addr(0, b"\x03" * 20)
        rows = {X: [(A, DAY, [], [(1, X)]), (B, later, [(A, 0)], [(1, Y)])],
                Y: [(B, later, [(A, 0)], [(1, Y)]), (C, DAY, [(B, 0)], [(1, z)])]}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "graph.html"
            with patch.object(lt, "Electrum"), patch.object(lt, "svg_of", return_value=None), \
                    patch.object(lt, "electrum_history", side_effect=lambda _, addr: rows[addr]) as get:
                lt.main(["forward", X, "--lang", "en", "--until", str(DAY), "-o", str(out)])
            page = out.read_text()
            self.assertIn("Partial coverage", page)
            self.assertIn("Spent after window", page)
            self.assertNotIn(f'id="{C}:0"', page)
            get.assert_called_once()

    def test_until_warns_when_all_receipts_are_pruned(self):
        rows = [(A, DAY + dt.timedelta(days=1), [], [(1, X)])]
        stderr = StringIO()
        with patch.object(lt, "Electrum"), patch.object(lt, "electrum_history", return_value=rows), \
                redirect_stderr(stderr), self.assertRaises(SystemExit):
            lt.main(["forward", X, "--lang", "en", "--until", str(DAY)])
        self.assertIn("No confirmed receipts", stderr.getvalue())
        self.assertIn("Partial coverage", stderr.getvalue())

    def test_split_rejoin_and_date_filter(self):
        earlier = DAY - dt.timedelta(days=2)
        rows = [(A, earlier, [], [(100, X)]),
                (B, earlier, [(A, 0)], [(30, Y), (60, Y)]),
                (C, DAY, [(B, 0), (B, 1)], [(80, X)])]
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                lt, "api_history", return_value=rows), patch.object(
                lt, "Electrum", side_effect=AssertionError), patch.object(
                lt, "svg_of", return_value=None):
            args = ["forward", X, "--mempool", "https://example.org/api"]
            out = Path(tmp) / "split.html"
            lt.main(args + ["--since", str(DAY), "-o", str(out)])
            page = out.read_text()
            self.assertEqual(page.count('class="candidate"'), 1)
            self.assertEqual(page.count(f'→ <a href="#{C}:0"'), 2)
            out = Path(tmp) / "early.html"
            lt.main(args + ["--until", str(earlier), "-o", str(out)])
            self.assertIn("Spent after window", out.read_text())
            self.assertNotIn('class="candidate"', out.read_text())

    def test_api_choice(self):
        with patch.object(lt, "api_history", return_value=[]) as api:
            with self.assertRaises(SystemExit):
                lt.main(["forward", X, "--mempool", "https://example.org/api", "-s", "node:1"])
            api.assert_not_called()
