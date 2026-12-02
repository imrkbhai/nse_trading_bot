import tempfile
import unittest
from pathlib import Path

from dashboard.pine_store import MAX_SOURCE_BYTES, PineStore, PineStoreError, script_title, slugify

SRC = '//@version=6\nindicator("My EMA", overlay=true)\nplot(ta.ema(close, 20))\n'


class PineStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "pine"
        self.store = PineStore(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_get_list_delete(self):
        summary = self.store.save("my-ema", SRC)
        self.assertEqual((summary["id"], summary["title"]), ("my-ema", "My EMA"))
        self.assertEqual(self.store.get("my-ema"), SRC)
        self.assertEqual([s["id"] for s in self.store.list()], ["my-ema"])
        self.store.delete("my-ema")
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(KeyError):
            self.store.get("my-ema")

    def test_rejects_unsafe_ids(self):
        for sid in ("../evil", "..\\evil", "Evil", "", "a/b", "x" * 65, ".hidden"):
            with self.assertRaises(PineStoreError, msg=sid):
                self.store.save(sid, SRC)
        self.assertFalse(any(Path(self.tmp.name).rglob("evil*")))

    def test_rejects_empty_and_oversized_source(self):
        with self.assertRaises(PineStoreError):
            self.store.save("blank", "   ")
        with self.assertRaises(PineStoreError):
            self.store.save("huge", "a" * (MAX_SOURCE_BYTES + 1))

    def test_manifest_names_are_unique_titles(self):
        self.store.save("a", SRC)
        self.store.save("b", SRC)
        self.store.save("c", '//@version=5\nstrategy(title="Breakout", overlay=true)\n')
        names = [e["name"] for e in self.store.manifest()]
        self.assertEqual(names, ["My EMA (a)", "My EMA (b)", "Breakout"])
        entry = self.store.manifest()[2]
        self.assertEqual((entry["language"], entry["enabled"], entry["category"]), ("pine", False, "My scripts"))
        self.assertIn("strategy(", entry["script"])

    def test_title_and_slug_helpers(self):
        self.assertEqual(script_title("plot(close)", "fallback"), "fallback")
        self.assertEqual(slugify("  My EMA / VWAP v2! "), "my-ema-vwap-v2")
        with self.assertRaises(PineStoreError):
            slugify("!!!")


if __name__ == "__main__":
    unittest.main()
