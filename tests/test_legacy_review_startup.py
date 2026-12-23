"""Preservation startup validates temporary SQLite files without changing a byte."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import tests
from server import store


ENV = "LEGACY_REVIEW_PRESERVE_RECORDS"


class LegacyReviewStartupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(ENV, None)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "offline database #1.db"
        self.shots = self.root / "shots"
        self.shots.mkdir()
        self.enterContext(patch.multiple(store.config, DB_PATH=self.db,
                                        DATA_DIR=self.root, SHOTS_DIR=self.shots))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("process forbidden")))
        store.init_db()

    def sql(self, script, args=()):
        with closing(sqlite3.connect(self.db)) as con:
            if args:
                con.execute(script, args)
            else:
                con.executescript(script)
            con.commit()

    def rows(self):
        with closing(sqlite3.connect(self.db)) as con:
            names = [row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {name: con.execute('SELECT * FROM "' + name.replace('"', '""') + '" ORDER BY rowid').fetchall()
                    for name in names}

    def files(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def preserve(self):
        with patch.dict(os.environ, {ENV: "1"}), \
                patch.object(store, "_con", side_effect=AssertionError("write-capable connection forbidden")):
            store.init_db()

    def assert_rejected_unchanged(self, reason):
        before = self.files()
        with self.assertRaisesRegex(RuntimeError, reason):
            self.preserve()
        self.assertEqual(self.files(), before)

    def seed_repair_candidates(self):
        display = self.shots / "r900_photo_sv0.png"
        display.write_bytes(b"offline fixture, never decoded")
        old = self.shots / f"r900_maps_{int(display.stat().st_mtime * 1000)}.png"
        self.display = str(display)
        self.assertFalse(old.exists())
        with closing(sqlite3.connect(self.db)) as con:
            for rid, conclusion, seq in ((1, "待核查", None), (900, "通过", 41), (901, "通过", 57),
                                          (902, "不通过", 83), (903, "待人工", None), (904, "核查中", None)):
                address = f"{rid} Main St, Caldwell, ID 83605"
                shots = [str(old), str(display)] if rid == 900 else []
                con.execute("""INSERT INTO records
                    (id,created_at,address,address_norm,source,listing_url,conclusion,notes,
                     screenshots,quality,price_check,price_history,email_trace,seq_pass,seq_fail,seq_manual)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (rid, "old", address, store.normalize(address), "crexi",
                     f"https://www.crexi.com/properties/{rid}", conclusion, "original evidence",
                     json.dumps(shots), '{"old_evidence":true}', '{"budget":[0,5000]}', '[{"old":true}]',
                     '{"old_trace":true}', seq if conclusion == "通过" else None,
                     seq if conclusion == "不通过" else None, seq if conclusion == "待人工" else None))
            failed = "902 Main St, Caldwell, ID 83605"
            con.execute("INSERT INTO known_addresses(address_norm,raw) VALUES (?,?)", (store.normalize(failed), failed))
            con.execute("INSERT INTO known_excluded(address_norm,raw,kind,reason,created_at) "
                        "VALUES ('outside','outside','failed','old','old')")
            con.execute("INSERT INTO smarty_cache VALUES ('outside','pass','old standard','old')")
            con.execute("INSERT INTO quota VALUES ('old',7)")
            con.execute("INSERT INTO failed_addresses VALUES ('outside','building','step4','old reason','old')")
            con.execute("INSERT INTO searched_pages VALUES ('outside',3,'old')")
            con.execute("INSERT INTO mined_suites VALUES ('outside','[]','old note','old')")
            con.execute("INSERT INTO page_limits VALUES ('outside',9,'old')")
            con.commit()

    def test_preservation_leaves_all_fields_sequences_evidence_and_database_bytes_unchanged(self):
        self.seed_repair_candidates()
        before_rows, before_files = self.rows(), self.files()
        with patch.object(store, "_migrate", side_effect=AssertionError("migration forbidden")), \
                patch.object(store, "repair_renamed_views", side_effect=AssertionError("repair forbidden")), \
                patch.object(store, "_finish_interrupted", side_effect=AssertionError("recovery forbidden")), \
                patch.object(store, "_separate_known_failures", side_effect=AssertionError("archive forbidden")), \
                patch.object(store, "_renumber_list", side_effect=AssertionError("renumber forbidden")):
            for _ in range(2):
                self.preserve()
        self.assertEqual(self.rows(), before_rows)
        self.assertEqual(self.files(), before_files)

    def test_connection_is_uri_readonly_and_query_only_without_write_statements(self):
        real_connect = sqlite3.connect
        statements = []
        def connect(database, **kwargs):
            self.assertTrue(database.startswith("file:"))
            self.assertTrue(database.endswith("?mode=ro"))
            self.assertNotIn("immutable", database)
            self.assertIn("%23", database)  # Path URI escaping, not a hand-built SQLite filename.
            self.assertTrue(kwargs["uri"])
            con = real_connect(database, **kwargs)
            con.set_trace_callback(statements.append)
            return con
        before = self.files()
        with patch.object(store.sqlite3, "connect", side_effect=connect) as opened:
            self.preserve()
        opened.assert_called_once()
        self.assertEqual(statements[:2], ["PRAGMA query_only=ON", "PRAGMA query_only"])
        self.assertTrue(all(sql.split()[0].upper() in ("PRAGMA", "BEGIN", "SELECT") for sql in statements))
        self.assertEqual(self.files(), before)

    def test_missing_database_or_parent_is_not_created(self):
        for path in (self.root / "absent.db", self.root / "absent-directory" / "absent.db"):
            with self.subTest(path=path), patch.object(store.config, "DB_PATH", path):
                self.assert_rejected_unchanged("refusing startup.*unable to open")
                self.assertFalse(path.exists())
        self.assertFalse((self.root / "absent-directory").exists())

    def test_memory_database_is_not_an_existing_preservable_file(self):
        with patch.object(store.config, "DB_PATH", ":memory:"):
            self.assert_rejected_unchanged("on-disk database")

    def test_empty_or_invalid_database_is_rejected_without_schema_creation(self):
        for data in (b"", b"not a sqlite database"):
            with self.subTest(data=data):
                self.db.write_bytes(data)
                self.assert_rejected_unchanged("refusing startup")

    def test_each_required_application_table_must_already_exist(self):
        original = self.db.read_bytes()
        for table in store._STARTUP_COLUMNS:
            if table == "sqlite_sequence":
                continue
            with self.subTest(table=table):
                self.db.write_bytes(original)
                self.sql(f'DROP TABLE "{table}";')
                self.assert_rejected_unchanged("missing table " + table)

    def test_all_migration_columns_and_base_columns_are_required_without_alter(self):
        original = self.db.read_bytes()
        cases = [("records", col) for col in ("source", "price_check", "price_history", "quality", "email_trace",
                                               "seq_pass", "seq_fail", "seq_manual", "notes")]
        cases.append(("known_addresses", "from_review"))
        for table, column in cases:
            with self.subTest(column=column):
                self.db.write_bytes(original)
                self.sql(f'DROP TRIGGER clear_changed_email_trace; ALTER TABLE "{table}" DROP COLUMN "{column}";')
                self.assert_rejected_unchanged("column " + table + r"\." + column)

    def test_missing_or_wrong_email_trace_trigger_is_not_created_or_repaired(self):
        original = self.db.read_bytes()
        for replacement in ("", "CREATE TRIGGER clear_changed_email_trace AFTER UPDATE ON records BEGIN SELECT 1; END;"):
            with self.subTest(replacement=replacement):
                self.db.write_bytes(original)
                self.sql("DROP TRIGGER clear_changed_email_trace;" + replacement)
                self.assert_rejected_unchanged("trigger clear_changed_email_trace")

    def test_incompatible_column_type_primary_key_and_unique_constraint_are_rejected(self):
        original = self.db.read_bytes()
        cases = [("DROP TABLE quota; CREATE TABLE quota(day INTEGER PRIMARY KEY,count TEXT);", "column quota"),
                 ("DROP TABLE quota; CREATE TABLE quota(day TEXT,count INTEGER);", "primary key for quota"),
                 ("DROP TABLE known_addresses; CREATE TABLE known_addresses(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  "address_norm TEXT,raw TEXT,from_review INTEGER);", "unique known_addresses")]
        for script, error in cases:
            with self.subTest(error=error):
                self.db.write_bytes(original)
                self.sql(script)
                self.assert_rejected_unchanged(error)

    def test_invalid_explicit_environment_never_falls_back_to_migration(self):
        before = self.files()
        for value in ("", "0", "true", " 1", "2"):
            with self.subTest(value=value), patch.dict(os.environ, {ENV: value}), \
                    patch.object(store, "_con", side_effect=AssertionError("fallback forbidden")), \
                    self.assertRaisesRegex(RuntimeError, "must be '1' or unset"):
                store.init_db()
        self.assertEqual(self.files(), before)

    def test_known_table_uniqueness_cannot_be_missing_partial_or_composite(self):
        original = self.db.read_bytes()
        for table in ("known_addresses", "known_excluded"):
            extra_columns = ",kind TEXT,reason TEXT,record_id INTEGER,created_at TEXT" if table == "known_excluded" else ",from_review INTEGER"
            for index_sql in ("", f"CREATE UNIQUE INDEX wrong_unique ON {table}(address_norm) WHERE raw!='';",
                              f"CREATE UNIQUE INDEX wrong_unique ON {table}(address_norm,raw);"):
                with self.subTest(table=table, index=index_sql):
                    self.db.write_bytes(original)
                    self.sql(f"DROP TABLE {table}; CREATE TABLE {table}(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                             f"address_norm TEXT,raw TEXT{extra_columns});" + index_sql)
                    self.assert_rejected_unchanged("unique " + table)

    def test_existing_journal_sidecars_are_rejected_before_sqlite_connect(self):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.db.with_name(self.db.name + suffix)
            sidecar.write_bytes(b"unresolved offline journal fixture")
            with self.subTest(suffix=suffix), \
                    patch.object(store.sqlite3, "connect", side_effect=AssertionError("must refuse before open")):
                self.assert_rejected_unchanged("SQLite sidecar " + suffix)
            sidecar.unlink()

    def test_live_temporary_wal_is_rejected_without_ignoring_or_changing_frames(self):
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("INSERT INTO quota VALUES ('uncheckpointed',11)")
            writer.commit()
            self.assertTrue(self.db.with_name(self.db.name + "-wal").is_file())
            with patch.object(store.sqlite3, "connect", side_effect=AssertionError("must not open WAL")):
                self.assert_rejected_unchanged("SQLite sidecar -wal")
            self.assertEqual(writer.execute("SELECT count FROM quota WHERE day='uncheckpointed'").fetchone()[0], 11)

    def test_default_startup_still_repairs_recovers_archives_and_renumbers(self):
        self.seed_repair_candidates()
        before = self.db.read_bytes()
        store.init_db()
        self.assertNotEqual(self.db.read_bytes(), before)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT seq_pass FROM records WHERE conclusion='通过' ORDER BY id").fetchall(), [(1,), (2,)])
            self.assertEqual(con.execute("SELECT seq_fail FROM records WHERE id=902").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT seq_manual FROM records WHERE id=903").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT conclusion FROM records WHERE id=904").fetchone()[0], "待重试")
            self.assertEqual(json.loads(con.execute("SELECT screenshots FROM records WHERE id=900").fetchone()[0]), [self.display])
            self.assertEqual(con.execute("SELECT COUNT(*) FROM known_addresses").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM known_excluded WHERE record_id=902").fetchone()[0], 1)

    def test_preservation_flag_does_not_make_runtime_store_connections_readonly(self):
        self.preserve()
        with patch.dict(os.environ, {ENV: "1"}):
            self.assertEqual(store.quota_incr(), 1)
            self.assertEqual(store.quota_today(), 1)
