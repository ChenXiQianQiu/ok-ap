import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from src.tasks.account import account_scope_store as store


class TestAccountScopeStore(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._store_path = str(Path(self._tmpdir) / "account_scoped_overrides.json")
        self._patcher = mock.patch.object(store, "_STORE_PATH", self._store_path)
        self._patcher.start()
        self.enterContext(mock.patch.object(store, "_LEGACY_STORE_PATH", str(Path(self._tmpdir) / "old.json")))
        self.enterContext(mock.patch.object(store, "_CACHE_MTIME", object()))
        self.enterContext(mock.patch.object(store, "_CACHE_DATA", store._new_store()))

    def tearDown(self):
        self._patcher.stop()
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_store(self, data):
        Path(self._store_path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_load_overrides_empty(self):
        result = store.load_overrides()
        self.assertEqual(result["account_list_text"], "")
        self.assertEqual(result["account_registry"], {})
        self.assertEqual(result["accounts"], {})

    def test_store_import_is_independent_of_task_mixins(self):
        # 用新解释器隔离其他测试已经导入的任务模块。
        result = subprocess.run(
            [
                sys.executable, "-c",
                "import sys\n"
                "from src.tasks.account import account_scope_store\n"
                "if 'src.core.base_mixin' in sys.modules:\n"
                "    raise RuntimeError('Account storage imported task mixins')",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sync_account_list_text_creates_accounts(self):
        summary = store.sync_account_list_text("user1\nuser2\nuser3")
        self.assertEqual(summary["created_count"], 3)
        self.assertEqual(summary["reused_count"], 0)

    def test_sync_account_list_text_reuses_existing(self):
        store.sync_account_list_text("user1\nuser2")
        summary = store.sync_account_list_text("user1\nuser2\nuser3")
        self.assertEqual(summary["created_count"], 1)
        self.assertEqual(summary["reused_count"], 2)

    def test_resolve_account_id(self):
        store.sync_account_list_text("testuser")
        account_id = store.resolve_account_id("testuser")
        self.assertTrue(account_id)
        self.assertTrue(account_id.startswith("acc_"))

    def test_resolve_account_id_not_found(self):
        self.assertEqual(store.resolve_account_id("nonexistent"), "")

    def test_set_and_get_task_overrides(self):
        store.sync_account_list_text("user1")
        account_id = store.resolve_account_id("user1")
        store.set_account_task_overrides(account_id, "TestTask", {"key1": "value1"})
        overrides = store.get_account_task_overrides(account_id, "TestTask")
        self.assertEqual(overrides["key1"], "value1")

    def test_remove_task_overrides(self):
        store.sync_account_list_text("user1")
        account_id = store.resolve_account_id("user1")
        store.set_account_task_overrides(account_id, "TestTask", {"key1": "value1"})
        store.remove_account_task_overrides(account_id, "TestTask")
        overrides = store.get_account_task_overrides(account_id, "TestTask")
        self.assertEqual(overrides, {})

    def test_atomic_write(self):
        store.sync_account_list_text("user1")
        self.assertTrue(Path(self._store_path).exists())
        data = json.loads(Path(self._store_path).read_text(encoding="utf-8"))
        self.assertIn("account_registry", data)

    def test_read_only_mappings_round_trip_with_nested_overrides(self):
        store.sync_account_list_text("alice")
        account_id = store.resolve_account_id("alice")
        store.set_account_task_overrides(account_id, "DailyTask", {"enabled": True, "names": ["a"]})
        original = store.load_overrides()
        registry = MappingProxyType({account_id: MappingProxyType(original["account_registry"][account_id])})
        names = ["a"]
        values = MappingProxyType({"enabled": True, "names": names})
        accounts = MappingProxyType({account_id: MappingProxyType({"DailyTask": values})})
        readonly = MappingProxyType({"account_list_text": "alice", "account_registry": registry, "accounts": accounts})

        self.assertEqual(store.save_overrides(readonly), original)
        names.clear()
        self.assertEqual(store.load_overrides(), original)
        self.assertEqual(store.load_overrides(force=True), original)

    def test_invalid_write_preserves_file_and_cache(self):
        store.sync_account_list_text("alice")
        original = store.load_overrides()
        before = Path(self._store_path).read_bytes()
        with self.assertRaises(TypeError):
            store.save_overrides(None)  # ty: ignore[invalid-argument-type]  # malformed external input
        with self.assertRaises(TypeError):
            store.update_overrides(mock.Mock(return_value=None))
        self.assertEqual(Path(self._store_path).read_bytes(), before)
        self.assertEqual(store.load_overrides(), original)

    def test_corrupt_file_backup(self):
        Path(self._store_path).write_text("NOT JSON {{{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            store.load_overrides(force=True)
        self.assertTrue(Path(f"{self._store_path}.corrupt").exists())


if __name__ == "__main__":
    unittest.main()
