"""Tests for fitting a database dump to the destination server and explaining import errors."""

import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wpmigrate.engine import sqldump
from wpmigrate.engine.sqldump import GROUP_MARKER, Marker, ServerSupport, Statement, StatementReader

# SHOW COLLATION rows of a MariaDB 10.11 server (the ones that matter here).
MARIADB = ServerSupport.from_rows([
    ["utf8mb4_general_ci", "utf8mb4", "Yes"], ["utf8mb4_bin", "utf8mb4", ""], ["utf8mb4_unicode_ci", "utf8mb4", ""],
    ["utf8mb4_unicode_520_ci", "utf8mb4", ""], ["utf8mb3_general_ci", "utf8mb3", "Yes"], ["utf8mb3_unicode_ci", "utf8mb3", ""],
    ["latin1_swedish_ci", "latin1", "Yes"], ["binary", "binary", "Yes"],
])
# A MySQL 5.7 server: no utf8mb3 name, no 0900 collations.
MYSQL57 = ServerSupport.from_rows([
    ["utf8mb4_general_ci", "utf8mb4", "Yes"], ["utf8mb4_unicode_ci", "utf8mb4", ""], ["utf8mb4_unicode_520_ci", "utf8mb4", ""],
    ["utf8mb4_bin", "utf8mb4", ""], ["utf8_general_ci", "utf8", "Yes"], ["utf8_unicode_ci", "utf8", ""],
])
CURSOR = "eyJzdGF0ZSI6Im5leHRfdGFibGUifQ=="


def group(sql: str) -> str:
    return sql + GROUP_MARKER + CURSOR + "\n"


def statements(sql: str) -> list:
    return [item for item in StatementReader(io.StringIO(sql, newline="")) if not isinstance(item, sqldump.Trailing)]


class ServerSupportTests(unittest.TestCase):
    def test_mysql8_collations_on_mariadb(self):
        self.assertEqual(MARIADB.collation("utf8mb4_0900_ai_ci"), "utf8mb4_unicode_520_ci")
        self.assertEqual(MARIADB.collation("utf8mb4_0900_as_cs"), "utf8mb4_bin")
        self.assertEqual(MARIADB.collation("utf8mb4_0900_bin"), "utf8mb4_bin")
        self.assertEqual(MARIADB.collation("utf8mb4_de_pb_0900_ai_ci"), "utf8mb4_unicode_520_ci")
        self.assertEqual(MARIADB.collation("utf8mb4_unicode_ci"), "utf8mb4_unicode_ci")  # known: unchanged

    def test_mariadb_collations_on_mysql57(self):
        self.assertEqual(MYSQL57.collation("utf8mb4_uca1400_ai_ci"), "utf8mb4_unicode_520_ci")
        self.assertEqual(MYSQL57.collation("utf8mb3_general_ci"), "utf8_general_ci")
        self.assertEqual(MYSQL57.charset("utf8mb3"), "utf8")
        self.assertIsNone(MYSQL57.charset("klingon"))
        self.assertIsNone(MYSQL57.collation("klingon_ci"))

    def test_mariadb11_uca1400_on_mysql8(self):
        # The real failure: "Unknown collation: 'utf8mb3_uca1400_ai_ci'" on a MySQL 8 destination.
        mysql8 = ServerSupport.from_rows([
            ["utf8mb4_0900_ai_ci", "utf8mb4", "Yes"], ["utf8mb4_unicode_520_ci", "utf8mb4", ""], ["utf8mb4_bin", "utf8mb4", ""],
            ["utf8mb3_general_ci", "utf8mb3", "Yes"], ["utf8mb3_unicode_520_ci", "utf8mb3", ""], ["utf8mb3_bin", "utf8mb3", ""],
        ])
        self.assertEqual(mysql8.collation("utf8mb3_uca1400_ai_ci"), "utf8mb3_unicode_520_ci")
        self.assertEqual(mysql8.collation("utf8mb3_uca1400_nopad_ai_ci"), "utf8mb3_unicode_520_ci")
        self.assertEqual(mysql8.collation("utf8mb3_uca1400_as_cs"), "utf8mb3_bin")
        self.assertEqual(mysql8.collation("utf8mb4_uca1400_ai_ci"), "utf8mb4_unicode_520_ci")
        self.assertEqual(mysql8.collation("utf8mb4_uca1400_swedish_ai_ci"), "utf8mb4_unicode_520_ci")
        report = sqldump.FixReport()
        fixed = sqldump.fix_statement("CREATE TABLE `t` (`a` varchar(10)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb3 COLLATE=utf8mb3_uca1400_ai_ci", mysql8, report)
        self.assertTrue(fixed.endswith("DEFAULT CHARSET=utf8mb3 COLLATE=utf8mb3_unicode_520_ci"))
        # A MySQL 5.7 destination only knows the name utf8.
        self.assertEqual(MYSQL57.collation("utf8mb3_uca1400_ai_ci"), "utf8_unicode_ci")

    def test_charset_default_when_no_preferred_collation(self):
        support = ServerSupport.from_rows([["latin1_swedish_ci", "latin1", "Yes"]])
        self.assertEqual(support.collation("latin1_german3_ci"), "latin1_swedish_ci")


class StatementReaderTests(unittest.TestCase):
    def test_quotes_comments_and_lines(self):
        sql = (
            "-- header; not a statement\n"
            "INSERT INTO `t` VALUES (1,'a;b'),(2,'it''s'),(3,'back\\\\'),(4,'x\\';y');\n"
            "/* block; comment */ CREATE TABLE `a;b` (`c` text);\n"
            "INSERT INTO t VALUES ('multi\nline; text');\n"
            "# hash comment;\n"
            "SELECT 1"
        )
        items = statements(sql)
        self.assertEqual(len(items), 4)
        self.assertTrue(items[0].sql.strip().endswith("(4,'x\\';y')"))
        self.assertEqual(items[1].line, 3)
        self.assertIn("`a;b`", items[1].sql)
        self.assertEqual(items[2].line, 4)
        self.assertIn("line; text", items[2].sql)
        self.assertEqual(items[3].sql.strip().splitlines()[-1], "SELECT 1")

    def test_delimiter_blocks(self):
        sql = "DELIMITER ;;\nCREATE TRIGGER t BEFORE INSERT ON x FOR EACH ROW BEGIN SET NEW.a = 1; SET NEW.b = 2; END ;;\nDELIMITER ;\nSELECT 2;\n"
        items = statements(sql)
        self.assertEqual([item.delimiter for item in items], [";;", ";"])
        self.assertIn("SET NEW.b = 2; END", items[0].sql)

    def test_markers_are_kept_apart(self):
        items = statements(group("SELECT 1;\n") + group("SELECT 2;\n"))
        self.assertEqual([type(item) for item in items], [Statement, Marker, Statement, Marker])

    def test_leading_words(self):
        self.assertEqual(sqldump.leading_words("/*!40000 DROP DATABASE IF EXISTS `x`*/"), ["DROP", "DATABASE", "IF"])
        self.assertEqual(sqldump.leading_words("-- c\n/* x */ USE `db`"), ["USE"])
        self.assertEqual(sqldump.leading_words("/*!50001 CREATE ALGORITHM=UNDEFINED */"), ["CREATE", "ALGORITHM"])


class FixStatementTests(unittest.TestCase):
    def fix(self, sql, support=MARIADB):
        report = sqldump.FixReport()
        return sqldump.fix_statement(sql, support, report), report

    def test_create_table_collations(self):
        sql = (
            "CREATE TABLE `wp_x` (\n  `a` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci DEFAULT 'COLLATE utf8mb4_0900_ai_ci',\n"
            "  `b` text COMMENT 'utf8mb4_0900_ai_ci'\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"
        )
        fixed, report = self.fix(sql)
        self.assertIn("COLLATE utf8mb4_unicode_520_ci DEFAULT 'COLLATE utf8mb4_0900_ai_ci'", fixed)
        self.assertIn("COMMENT 'utf8mb4_0900_ai_ci'", fixed)  # quoted text is left alone
        self.assertTrue(fixed.endswith("COLLATE=utf8mb4_unicode_520_ci"))
        self.assertEqual(report.collations["utf8mb4_0900_ai_ci -> utf8mb4_unicode_520_ci"], 2)

    def test_rows_are_never_changed(self):
        sql = "INSERT INTO `wp_posts` VALUES (1,'CREATE DATABASE x; USE y; DEFINER=`a`@`b` COLLATE utf8mb4_0900_ai_ci')"
        fixed, report = self.fix(sql)
        self.assertEqual(fixed, sql)
        self.assertFalse(report.changed)

    def test_database_statements_are_dropped(self):
        for sql in (
            "CREATE DATABASE /*!32312 IF NOT EXISTS*/ `old` /*!40100 DEFAULT CHARACTER SET utf8mb4 */",
            "create schema old", "USE `old`", "/*!40000 DROP DATABASE IF EXISTS `old`*/", "ALTER DATABASE `old` CHARACTER SET utf8mb4",
            "LOCK TABLES `wp_posts` WRITE", "UNLOCK TABLES",
            "SET @MYSQLDUMP_TEMP_LOG_BIN = @@SESSION.SQL_LOG_BIN", "SET @@SESSION.SQL_LOG_BIN= 0",
            "SET @@GLOBAL.GTID_PURGED=/*!80000 '+'*/ '3E11FA47-71CA-11E1-9E33-C80AA9429562:1-5'",
        ):
            fixed, _ = self.fix(sql)
            self.assertIsNone(fixed, sql)

    def test_definers(self):
        view = "/*!50001 CREATE ALGORITHM=UNDEFINED */\n/*!50013 DEFINER=`old_user`@`localhost` SQL SECURITY DEFINER */\n/*!50001 VIEW `v` AS select 1 AS `a` */"
        fixed, report = self.fix(view)
        self.assertIn("DEFINER=CURRENT_USER SQL SECURITY DEFINER", fixed)
        self.assertEqual(report.definers, 1)
        for sql in (
            "CREATE DEFINER='root'@'%' PROCEDURE p() SELECT 1",
            "CREATE DEFINER = root@localhost TRIGGER t BEFORE INSERT ON x FOR EACH ROW SET NEW.a = 1",
            "CREATE DEFINER=`a``b`@`h` EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1",
        ):
            fixed, report = self.fix(sql)
            self.assertIn("DEFINER=CURRENT_USER", fixed)
            self.assertNotIn("@", fixed)
        fixed, report = self.fix("CREATE DEFINER=CURRENT_USER() VIEW v AS SELECT 1")
        self.assertEqual(report.definers, 0)

    def test_session_settings(self):
        fixed, _ = self.fix("/*!50003 SET collation_connection  = utf8mb4_0900_ai_ci */")
        self.assertIn("utf8mb4_unicode_520_ci", fixed)
        fixed, _ = self.fix("SET NAMES utf8mb3 COLLATE utf8mb3_general_ci", MYSQL57)
        self.assertEqual(fixed, "SET NAMES utf8 COLLATE utf8_general_ci")
        fixed, _ = self.fix("SET character_set_client = @saved_cs_client")
        self.assertEqual(fixed, "SET character_set_client = @saved_cs_client")

    def test_unknown_names_are_reported(self):
        _, report = self.fix("CREATE TABLE x (a text) DEFAULT CHARSET=klingon")
        self.assertEqual(report.unknown, {"klingon"})

    def test_without_server_details_only_collations_stay(self):
        report = sqldump.FixReport()
        fixed = sqldump.fix_statement("CREATE TABLE x (a int) COLLATE=utf8mb4_0900_ai_ci", None, report)
        self.assertIn("utf8mb4_0900_ai_ci", fixed)


class UnwrapTests(unittest.TestCase):
    def test_unwrap_versioned(self):
        self.assertEqual(sqldump.unwrap_versioned("/*!40101 SET NAMES utf8mb4 */"), "SET NAMES utf8mb4")
        view = "-- c\n/*!50001 CREATE ALGORITHM=UNDEFINED */\n/*!50013 DEFINER=CURRENT_USER SQL SECURITY DEFINER */\n/*!50001 VIEW `v` AS select '*/' AS `a` */"
        self.assertEqual(sqldump.unwrap_versioned(view), "CREATE ALGORITHM=UNDEFINED DEFINER=CURRENT_USER SQL SECURITY DEFINER VIEW `v` AS select '*/' AS `a`")
        self.assertIsNone(sqldump.unwrap_versioned("CREATE TABLE t (a int) /*!40100 DEFAULT CHARSET=latin1 */"))
        self.assertEqual(sqldump.unwrap_versioned("/*!80016 SET x=1 */"), "")


class PrepareDumpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_grouped_dump_keeps_groups_and_offsets_work(self):
        source = self.dir / "db.sql"
        rows = "INSERT INTO `t` VALUES (1,'COLLATE utf8mb4_0900_ai_ci'),(2,'b');\n"
        source.write_text(
            group("SET @OLD_SQL_MODE=@@SQL_MODE;\n")
            + group("CREATE DATABASE `old`;\n")
            + group("--\n-- Table structure for table `t`\n--\n\nDROP TABLE IF EXISTS `t`;\nCREATE TABLE `t` (`a` int) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;\n")
            + group(rows),
            encoding="utf-8",
        )
        target = self.dir / "fixed.sql"
        report = sqldump.prepare_dump(source, target, MARIADB, deferred_file=self.dir / "after.json")
        text = target.read_text(encoding="utf-8")
        self.assertEqual(text.count(GROUP_MARKER), 4)
        self.assertIn("DO 0;\n" + GROUP_MARKER, text)  # the emptied group still has a statement
        self.assertIn("COLLATE=utf8mb4_unicode_520_ci;", text)
        self.assertIn(rows, text)  # rows byte for byte
        self.assertEqual(len(report.database_statements), 1)
        self.assertFalse((self.dir / "after.json").exists())

    def test_plain_dump_is_grouped_and_triggers_wait(self):
        source = self.dir / "plain.sql"
        source.write_text(
            "/*!40101 SET NAMES utf8mb4 */;\nCREATE DATABASE x;\nUSE x;\nLOCK TABLES `t` WRITE;\n"
            "CREATE TABLE `t` (`a` int) COLLATE=utf8mb4_0900_ai_ci;\nINSERT INTO `t` VALUES (1);\nUNLOCK TABLES;\n"
            "DELIMITER ;;\n/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ /*!50003 TRIGGER `tr` BEFORE INSERT ON `t` FOR EACH ROW BEGIN SET NEW.a = 1; END */;;\nDELIMITER ;\n",
            encoding="utf-8",
        )
        target = self.dir / "fixed.sql"
        report = sqldump.prepare_dump(source, target, MARIADB, deferred_file=self.dir / "after.json", preamble="SET AUTOCOMMIT=0;\n")
        text = target.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("SET AUTOCOMMIT=0;\n" + GROUP_MARKER + sqldump.NEW_GROUP_CURSOR))
        self.assertNotIn("DATABASE", text)
        self.assertNotIn("LOCK TABLES", text)
        self.assertTrue(text.endswith(GROUP_MARKER + sqldump.NEW_GROUP_CURSOR + "\n"))
        deferred = json.loads((self.dir / "after.json").read_text())
        self.assertEqual(len(deferred), 1)
        self.assertIn("DEFINER=CURRENT_USER", deferred[0])
        self.assertEqual(report.deferred, 1)
        self.assertEqual(report.definers, 1)
        # Every group can be read back the way the importer reads it.
        for chunk in text.split(GROUP_MARKER)[:-1]:
            self.assertTrue(statements(chunk.split("\n", 1)[-1] if chunk.startswith(sqldump.NEW_GROUP_CURSOR) else chunk))

    def test_gzip_input(self):
        import gzip

        source = self.dir / "plain.sql.gz"
        with gzip.open(source, "wt", encoding="utf-8") as handle:
            handle.write("CREATE TABLE t (a int);\nINSERT INTO t VALUES (1);\n")
        target = self.dir / "fixed.sql"
        report = sqldump.prepare_dump(source, target, MARIADB)
        self.assertEqual(report.statements, 2)
        self.assertIn("INSERT INTO t VALUES (1);", target.read_text())

    def test_plain_copy_drops_markers(self):
        source = self.dir / "db.sql"
        source.write_text(group("SELECT 1;\n") + group("SELECT 2;\n"))
        sqldump.write_plain_copy(source, self.dir / "plain.sql")
        self.assertEqual((self.dir / "plain.sql").read_text(), "SELECT 1;\nSELECT 2;\n")


class DiagnosisTests(unittest.TestCase):
    def test_explain(self):
        cause, fix = sqldump.explain("Unknown collation: 'utf8mb4_0900_ai_ci'")
        self.assertIn("utf8mb4_0900_ai_ci", cause)
        self.assertIn("utf8mb4_unicode", fix)
        cause, _ = sqldump.explain("Access denied; you need (at least one of) the SUPER or SET_USER_ID privilege(s) for this operation")
        self.assertIn("belong to a database user", cause)
        cause, _ = sqldump.explain("something new")
        self.assertIn("refused a statement", cause)

    def test_database_message(self):
        self.assertEqual(sqldump.database_message("The target database statement failed: Unknown collation: 'x'"), "Unknown collation: 'x'")

    def test_locate_failure_line_in_plain_copy(self):
        with TemporaryDirectory() as tmp:
            dump = Path(tmp) / "db.sql"
            first = group("SET @A=1;\n")
            second = group("--\n-- Table structure for table `wp_x`\n--\n\nDROP TABLE IF EXISTS `wp_x`;\nCREATE TABLE `wp_x` (\n  `a` int,\n  `b` text COLLATE klingon_ci\n) ENGINE=InnoDB;\n")
            dump.write_text(first + second, encoding="utf-8")
            offset = len(first.encode())
            diagnosis = sqldump.locate_failure(dump, offset, "The target database statement failed: Unknown collation: 'klingon_ci'")
            sqldump.write_plain_copy(dump, Path(tmp) / "plain.sql")
            plain = (Path(tmp) / "plain.sql").read_text().splitlines()
            self.assertIn("klingon_ci", plain[diagnosis.line - 1])
            self.assertEqual(diagnosis.table, "wp_x")
            self.assertIn((diagnosis.line, "  `b` text COLLATE klingon_ci"), diagnosis.excerpt)

    def test_locate_failure_syntax_error_line(self):
        with TemporaryDirectory() as tmp:
            dump = Path(tmp) / "db.sql"
            dump.write_text(group("CREATE TABLE `t` (\n  `a` int,\n  `b` int whatever\n);\n"), encoding="utf-8")
            diagnosis = sqldump.locate_failure(dump, None, "You have an error in your SQL syntax; check the manual near 'whatever\n)' at line 3")
            self.assertEqual(diagnosis.line, 3)


if __name__ == "__main__":
    unittest.main()


class ImportHelpersTests(unittest.TestCase):
    def test_describe_fixes(self):
        from wpmigrate.engine.dbimport import describe_fixes

        report = sqldump.FixReport()
        self.assertEqual(describe_fixes(report, "u"), [])
        report.collations["utf8mb4_0900_ai_ci -> utf8mb4_unicode_520_ci"] += 3
        report.database_statements += ["CREATE DATABASE", "USE"]
        report.definers = 1
        text = " ".join(describe_fixes(report, "site_user"))
        self.assertIn("utf8mb4_0900_ai_ci → utf8mb4_unicode_520_ci", text)
        self.assertIn("Left out 2 statements", text)
        self.assertIn("database user site_user", text)

    def test_old_address_replacements(self):
        from wpmigrate.engine.destination import old_address_replacements

        pairs = old_address_replacements("old.example", "https://new.example/")
        self.assertIn(("https://old.example", "https://new.example"), pairs)
        self.assertIn(("http://old.example", "https://new.example"), pairs)
        self.assertIn(("https:\\/\\/old.example", "https:\\/\\/new.example"), pairs)
        self.assertFalse(any(old == "old.example" for old, _ in pairs))  # e-mail addresses stay

    def test_db_file_option(self):
        from wpmigrate.cli import build_parser

        args = build_parser().parse_args(["--db-file", "/tmp/fixed.sql"])
        self.assertEqual(args.db_file, "/tmp/fixed.sql")
