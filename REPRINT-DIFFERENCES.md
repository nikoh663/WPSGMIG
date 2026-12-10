# Where Reprint differed from its docs

These were checked against Reprint client v0.11.8, built from the `v0.11.8` tag,
and the handbook in that same tag (`docs/handbook/`). Every command, flag and
field name the tool uses was taken from that source and from each command's
`--help`.

1. **`apply-runtime --runtime=none` is rejected.**
   - What the docs say: `commands.md` lists `none` as a valid value of
     `--runtime` for both `pull` and `apply-runtime`.
   - What happened: `apply-runtime` fails with "Unknown runtime: none. Valid
     runtimes: php-builtin, nginx-fpm, playground-cli". The applier in
     `target-runtime/functions.php` removes `none` from the list. Only `pull`
     accepts it.
   - Workaround: the tool runs `--runtime=php-builtin` into a private folder,
     then deletes the generated `runtime.php` and `start.sh`. They are not used,
     and they contain the database password.

2. **The destination database password is stored in plain text.**
   - What the docs say: they never say so, and they never warn that the state
     folder holds a password. They only say to keep it out of the web root.
     `runtime.md` hints at it ("otherwise you inherit `db-apply`'s ... password").
   - What happened: `db-apply` saves `--target-pass` as `target_pass` in its
     state (`pull/state.json`), and the php-builtin `runtime.php` embeds it too.
   - Workaround: the state folder is 0700. After a successful run the tool
     deletes Reprint's state and keeps only its audit log. If the run stops
     before that, the summary warns about it.

3. **Secrets can only be passed on the command line.**
   - What the docs say: they don't flag this. Every example passes the secret
     in argv.
   - What happened: `--target-pass` and `--secret` (the connection token) have
     no environment variable, file or stdin form. In argv they show in the
     process list. `MYSQL_PASSWORD` exists, but only for `db-pull
     --sql-output=mysql`.
   - Workaround: the tool starts PHP with a short fixed launcher (`php -r`).
     The launcher reads the secret arguments as JSON from stdin and adds them to
     Reprint's arguments inside the process, so they never appear in argv.

4. **Re-running a finished `db-apply` is an error.**
   - What the docs say: they say "run the same command" to continue. For a
     finished `files-pull`, `file-transfers.md` documents that `--abort` is
     needed first, but nothing like that is said for `db-apply`.
   - What happened: running `db-apply` again after it completed fails with
     "already completed. Use --abort".
   - Workaround: the tool records in its own state that the import is done and
     never repeats it.

5. **Moving a site into a subfolder of its own domain doubles some links.**
   - What the docs say: `--new-site-url` (and `--rewrite-url FROM TO`)
     replaces the old address with the new one.
   - What happened: with `--new-site-url=https://example.com/new` for a site at
     `https://example.com`, links inside post content came out as
     `https://example.com/new/new/page/`. Menu links, options and post meta
     were fine. `StructuredDataUrlRewriter::rewrite_urls()` rewrites each URL
     found in block markup with `set_url()`, then runs
     `replace_url_bases_in_current_token()` over the same token. When the new
     address still contains the old one, the second pass matches again.
     Reproduced with `db-rewrite-urls` on a test table.
   - Workaround: when the new address contains the old one, the tool rewrites
     in two steps: old address to `https://wpmigrate-new-address.invalid`
     during `db-apply`, then that to the new address with WP-CLI's
     `search-replace` (plus a small fixed `wp eval-file` script for tables
     without a primary key, which `search-replace` skips). Neither step's
     target contains its source. `db-rewrite-urls` is only the fallback when
     WP-CLI cannot run: it checks one record per step and took more than 20
     minutes on a real 467 MB database, against a few seconds for WP-CLI.

6. **`db-apply` copies the dump as the source server wrote it.**
   - What the docs say: nothing about moving between MySQL and MariaDB
     versions.
   - What happened: a site whose database runs on MySQL 8 stopped the import
     on MariaDB 10.11 with "Unknown collation: 'utf8mb4_0900_as_cs'", because
     the dump carries `SHOW CREATE TABLE` output unchanged. Reproduced with
     wpmigrate 1.3.9 (`e2e/results/21-before-mysql8-to-mariadb.txt`).
   - Workaround: before `db-apply` the tool rewrites the dump for the
     destination server (collations, character sets, `CREATE DATABASE`/`USE`,
     `DEFINER`), keeping Reprint's group markers so the import can still
     resume. Rows are copied byte for byte.

7. **`db-apply` and dumps from other tools.** These came up while making the
   tool import a file the person supplies (phpMyAdmin or mysqldump):
   - A statement that is entirely inside executable comments, such as
     mysqldump's `/*!40101 SET NAMES utf8mb4 */;` or its views, is skipped,
     and a group holding only such statements fails with "db.sql contains an
     SQL group with no complete statement". The tool unwraps these
     statements.
   - Addresses are only rewritten in values written as `FROM_BASE64('...')`,
     as Reprint's own exporter writes them. Ordinary quoted strings keep the
     old address. The tool changes the address in such a file afterwards with
     WP-CLI's `search-replace`.
   - Views and triggers are not copied by the exporter at all (only base
     tables), so a site's views and triggers have to come from a dump made
     with another tool.

## Not Reprint, but worth knowing

- The `reprint.phar` download from wordpress.org could not be tested, because
  wordpress.org is not reachable from the test machine. The tests used a phar
  built from the v0.11.8 tag with Box 4.7.0 (`--reprint-phar`).
- The server plugin used on the test source sites was built from the same tag,
  without the PHP 5.6 compatibility step of the official build. The sites ran
  PHP 8.2, so this should not matter.
