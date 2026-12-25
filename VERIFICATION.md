# Verification

Each scenario was run end to end with `wpmigrate.pyz`. All scenarios were run again on version 1.3.9. Version 1.4.0 (database import fixes) was checked with scenarios 20 to 23 below and with scenarios 1, 9, 17 and 19 again; 1.4.1 with scenarios 24 and 25 and scenario 1 again; 1.4.2 with scenario 26 and scenarios 1 and 20 again. The
tool ran as an unprivileged user (`wpuser`) inside a pseudo-terminal, typing
answers the way a person would. The full output of each run is in
`e2e/results/`, followed by independent checks made with curl, WP-CLI and SQL.

**Test setup** (Docker, see `e2e/env/`):

- Two source WordPress sites: `src-a.test` (normal) and `src-b.test` (with
  `DISALLOW_FILE_MODS`).
- A destination web server that serves `/home/wpuser/www/<domain>/public_html`
  over HTTPS, with Apache `SymLinksIfOwnerMatch` and running as another user.
- A separate database server (MariaDB 10.11).
- A MariaDB 11.4 copy of that database (`e2e/env/setup-mariadb11.sh`,
  switched with `use-mariadb11.sh on|off`) and a MySQL 8.0 destination
  database (`e2e/env/reset-dest-mysql8.sh`, `--db-host=172.30.0.15`).
- For the database import checks (1.4.0): a third source, `src-c.test`, whose
  database runs on MySQL 8.0 (`e2e/env/setup-mysql8.sh`). It has a plugin-style
  table with `utf8mb4_0900_ai_ci` and a `utf8mb4_0900_as_cs` column, and a view
  and a trigger with `DEFINER=root@%`.

| # | Scenario from the spec | Output | Result |
|---|---|---|---|
| 1 | Clean run into an empty folder | `01-clean.txt` | Pass. The site and a page load at https://dest.test with the right content and rewritten asset URLs. Neither password appears in the private folder or the site folder (outside `wp-config.php`). |
| 2 | Interrupted during download, then resumed | `02a-interrupt.txt`, `02b-resume.txt` | Pass. Ctrl+C partway through the file download gives exit 14. The next run asks whether to continue (in 1.5.0: "continue where we left off, start again from the very beginning, or copy a different site"), carries on from where the download stopped, and finishes. The site loads. |
| 2b | Dropped SSH session | `02c-ssh-drop.txt`, `02d-after-ssh-drop.txt` | Pass. The terminal is closed during the download. The tool finishes the download in the background and stops cleanly at the first question it cannot ask. The next run continues and finishes. |
| 3 | Wrong password | `03-wrong-password.txt` | Pass. 3 tries (3 login POSTs in the log), then it stops with exit 10. The typed passwords are not in any file. |
| 4 | `DISALLOW_FILE_MODS`, manual fallback | `04-file-mods-manual.txt` | Pass. The install is refused, so the tool prints the Migration Token and click-by-click steps. The first Enter correctly reports that the site is not authorized yet. After the plugin is installed and the token enrolled, it continues and the site loads. |
| 5 | Existing site, "remove and replace" | `05-remove.txt` | Pass. Removal needs the domain typed in. It reuses the old site's database details, removes the non-WordPress file (google1234.html) when told to (backup is the default; it can also be moved to another folder), and the new site loads. |
| 6 | Existing site, "keep", subdomain folder created while waiting | `06-keep.txt` | Pass. The old site moves to `old.dest.test/public_html` and boots under WP-CLI with home `https://old.dest.test`, `blog_public` 0, and its links rewritten. The new site loads at https://dest.test. Separate databases (site_old and site_new). |
| 7 | "Keep", subdomain folder never created | `07-keep-no-subdomain.txt` | Pass. It offers check again, another path, or cancel. Nothing is moved, the old site is still served, and the new database stays empty. Exit 14. |
| 8 | Stopped at stage 7, continued later with credentials | `08a-stop-at-database.txt`, `08b-continue-with-database.txt` | Pass. Ctrl+C at "Database host". The next run skips straight to the database questions (the folder answer was kept) and finishes. |
| 9 | Subfolder chosen at the folder question | `09-subfolder.txt` | Pass. `blog` creates the folder and suggests https://dest.test/blog. The database address is rewritten, the `.htaccess` rules are adjusted, and the home page and a page load under /blog/. |
| 10 | Started inside a subfolder (`<domain>/public_html/new`), Enter pressed for every default | `12-started-in-subfolder.txt` | Pass. The tool suggests https://dest.test/new as the address. The database address and the `.htaccess` rules use /new, and the home page and a page load under /new/. Added after a real run kept the old address. |
| 11 | Same site copied again into the same folder after a finished copy | `13-copy-again.txt` | Pass. The tool asks whether to copy again from the start, then treats the earlier copy as an existing site: remove needs the domain typed, and its database details are offered again. The site loads under /new/. |
| 12 | Size report and leftover backups | `01-clean.txt`, `14-keep-backups.txt` | Pass. The test site has backups from All-in-One WP Migration, UpdraftPlus and Duplicator (never copied), plus a 25 MB zip, a backup folder, a renamed export and a database dump. The tool shows files and database sizes, says about 55 MB of plugin backups, cache and logs stay behind, numbers the four leftovers (34.3 MB) and asks. Enter (the default) copies none of them. Picking "let me pick" and then `1` copies only the 25 MB zip and none of the other three. |
| 13 | Existing site in a subfolder (`public_html/new`), "keep" | `15-keep-in-subfolder.txt` | Pass. The old site moves to `<base>/old.dest.test/public_html` (next to the domain's folder, not inside it), boots under WP-CLI at https://old.dest.test with its `.htaccess` reset to `/`, and the copy loads at https://dest.test/new. Added after a real run offered a folder nested inside the domain's folder. |
| 14 | Existing site, "keep", the new subdomain folder holds only host files (`.well-known`, `Default.html`) | `16-keep-harmless-files.txt` | Pass. The tool does not ask about them, says it left them as they are, and moves the old site in next to them. Both are still there afterwards, and both sites load. |
| 15 | Site copied into a subfolder of its own address (`https://src-a.test` to `https://src-a.test/new`) | `17-same-domain-subfolder.txt` | Pass. Links in post content, the menu, post meta and serialized options all point to `https://src-a.test/new/...`, with no `/new/new` and no temporary address left anywhere, including the guid and a table without a primary key (plain and serialized values). The address step took about 3 seconds with WP-CLI. Added after a real run gave `/new/new/` links. The test web server does not answer for src-a.test, so the online check reports 404 there. |
| 16 | Existing site, "keep", other files moved along with the old site | `18-keep-move-other-files.txt` | Pass. Choosing "Move them to the old site's folder" puts google1234.html in `old.dest.test/public_html` and not in the backup folder. Both sites load. |
| 17 | `--install-plugins` with two plugin zips and one directory slug | run by hand with the non-interactive command from the README | Pass. After the copy answered, both zip plugins were installed and active (their activation hooks ran), and the copy still answered 200. The slug could not be downloaded because wordpress.org is blocked on the test machine: the tool warned, named it, printed the command to retry, and finished normally. |
| 18 | Wrong database password, then the right one | `19-wrong-db-password.txt` | Pass. The host is not asked for. After the wrong password the tool says it was not accepted and offers: type them again, change the host, or stop. Enter kept the name and user, the right password connected, and the site loads. The summary ends with the hosts-file line `172.30.0.20 dest.test www.dest.test` (given with `--server-ip`, and confirmed by asking that web server for the site). |
| 19 | Plugins asked for during setup: one already active on the old site, one there but inactive, one new, one that does not exist | `20-plugins.txt` | Pass. The tool lists each plugin with its result: "was already installed and active", "was already installed; now active", "installed and activated", and "could not be installed" with WP-CLI's reason and the retry command. All three real plugins are active on the copy afterwards. Added after a real run showed nothing about plugins. |
| 20 | MySQL 8 site into a MariaDB database, before the fix (1.3.9) | `21-before-mysql8-to-mariadb.txt` | The failure reproduced: "Importing the database failed: The target database statement failed: Unknown collation: 'utf8mb4_0900_as_cs'", exit 13. |
| 21 | Same site with 1.4.0 | `21-mysql8-to-mariadb.txt` | Pass. The tool says it changed `utf8mb4_0900_ai_ci → utf8mb4_unicode_520_ci` and `utf8mb4_0900_as_cs → utf8mb4_bin`, the import finishes and the copy loads. In the copy the table and columns use those collations, and a row containing the text `COLLATE utf8mb4_0900_ai_ci` is unchanged. Preparing the file took 0.1 s. |
| 22 | An import error the tool cannot fix (a MySQL 8 functional index, `KEY ((lower(email)))`), stop, fix the file by hand, run again | `22a-import-error-stop.txt`, `22b-import-fixed-copy.txt` | Pass. The tool shows MariaDB's message, what it means, "line 108 of .../database-to-fix.sql (table wp_mysql8_fx)" with the lines around it and the failing one marked, how to fix it, and the `nano +108 ...` and `scp ...` commands. "Stop here" exits with 13. After the line was fixed with sed, the next run shows the problem again ("Last time, ..."), Enter takes the fixed file, and the import and the rest of the copy finish. The table has the plain index and the copy loads. |
| 23 | `--db-file` with a gzipped mysqldump of the MySQL 8 database (`--databases --triggers --routines`) | `23-db-file-mysqldump.txt` | Pass. The tool lists what it changed in the file: collations, 3 `CREATE DATABASE`/`USE` statements left out, 2 definers set to the copy's user, 1 trigger added after the tables. In the copy the view and the trigger belong to `site_new@%` and the trigger fires; `home` and `siteurl` are https://dest.test (changed by WP-CLI, 11 replacements) and no post still has the old address. |
| 24 | The real failure: a site on MariaDB 11.4 into a MySQL 8.0 database, before the fix (1.3.9) | `24-before-mariadb11-to-mysql8.txt` | Reproduced: "Unknown collation: 'utf8mb4_uca1400_ai_ci'", exit 13 (the real run hit `utf8mb3_uca1400_ai_ci`; the test site has both). MariaDB 10.11 knows the `uca1400` collations, so a MariaDB destination cannot show this. |
| 25 | Same site with 1.4.1, plugins saved from an earlier run | `24-mariadb11-to-mysql8-plugins-saved.txt` | Pass. No plugin question; "Once the copy works I will install and activate wpm-test-ai, wpm-test-cache", and both are installed and active at the end. The tool reports `utf8mb4_uca1400_ai_ci → utf8mb4_unicode_520_ci` and `utf8mb3_uca1400_ai_ci → utf8mb3_unicode_520_ci`; in the copy the tables use those collations, the row is intact, and the copy loads. Scenario 1 (nothing saved) still asks once and saves the answer. |
| 26 | 1.4.3: nothing given on the command line, Enter at the plugin screen | `25-default-plugins.txt` (and 01, 20 again) | Pass. The tool lists the built-in plugins and asks "Install them? (Answer n to leave them out.) [Y/n]"; Enter keeps them. The test machine cannot reach wordpress.org, so each one is reported as "could not be installed" with the retry command, and the copy finishes. Scenario 20 (`--install-plugins` with zips) installs and lists each one without asking. |
| 27 | 1.4.3: helper plugin already installed on the original site, `n` at the plugin screen | `26-plugins-opt-out-helper-already-there.txt` | Pass. "Fine, I will not install any plugins on the copy." At the end the tool removes the helper plugin from the original site even though it was there before the run ("Removed the helper plugin from your original site"), and WP-CLI on the original site shows it is not installed. |

Extra runs for the layout decision: `10-layout-link.txt` (symlinks: 403,
removed from the tool) and `11-layout-copy.txt` (copy: works, no symlinks).

Unit tests: 103 pass on Python 3.13 and on Python 3.10. A 422 MB generated dump in the transfer engine's format is prepared in about 4 seconds.

## Bugs found and fixed during testing

- A real run into `/new` on the same domain gave links such as `/new/new/reviews/`. It is caused by the transfer engine (see REPRINT-DIFFERENCES.md, item 5) and only shows when the new address contains the old one, so the earlier tests, which copied to another domain, could not see it. Scenario 17 and unit tests now cover it.
- Scenario 2 failed once in the final pass: the resume run said "Another Reprint process is using the state directory". Ctrl+C had left Reprint running in the background for a while. The tool now stops Reprint and waits for it to exit before it quits, and the transcript checks that no Reprint process is left.
- Scenario 9 first failed: inner pages answered 404 under /blog/. The copied
`.htaccess` still had `RewriteBase /`. The tool now rewrites the standard
WordPress block to match the new address's path, and a unit test covers it.

## Not tested

- The database import fixes against MySQL 5.7 or MariaDB 11 as the
  destination; unit tests cover the collation choices for MySQL 5.7
  (`utf8mb3` to `utf8`, MariaDB's `uca1400` collations).

- Downloading `reprint.phar` and the plugin from wordpress.org is blocked from
  the test machine, so the tests pass a phar built from the v0.11.8 tag with
  `--reprint-phar`. Both downloads did work in a real run on shared hosting.
- Real CAPTCHA, two-factor, Cloudflare or other bot-check pages, and security
  plugins that rename wp-login.php. Only unit tests with sample pages cover
  these: the tool recognises them and switches to the manual steps.
- A source site that uses a connection token instead of key enrollment. The
  code path exists, but the test sites accepted keys.
- Real shared hosting. Only a Docker imitation was used: separate users, a
  0700 home folder, `SymLinksIfOwnerMatch`, and no root.
- Old PHP versions on the destination. Only PHP 8.3 on the command line and
  PHP 8.2 on the web were used, so the PHP-mismatch warning was seen only by
  reading the code path.
- The size of plugin backups comes from WordPress's Site Health numbers. On a
  very large site WordPress may give up on that count, and then the tool only
  names the backup plugins it can see. Plugins whose backup folder holds only
  the archives themselves (no `index.php` next to them) are not named.
- Speed on real hosting. On the test machine a 386 MB site (197 MB of files, 189 MB of database) copies in about 36 seconds, so the tool itself adds little; on real hosting the time depends on how fast the old site can send its files and how fast the new database imports. The summary now shows how long each step took.
- Finding the server's IP address by itself (`dig +short $(hostname)`). The test machine's name has no public address, so only unit tests with sample `dig` and resolver answers cover it.
- Very large sites. The test site is about 390 MB: 197 MB in 3,843 files and a 189 MB database.

## 1.5.0: starting fresh after a failed attempt

Checked with unit tests (`tests/test_state.py`, `FreshStartTests`) and by
running the built `wpmigrate.pyz` in a pseudo-terminal with `e2e/drive.py`:

- A run that stopped part of the way, run again with Enter at the new
  question, continues where it stopped (unchanged behaviour; the scenarios that
  resume now expect the new question).
- Choosing "Start again from the very beginning" (or `--fresh` /
  `WPMIGRATE_FRESH=1`) asks the site questions again and runs every stage from
  the start. `download/`, `reprint-state/`, `tools/` and the cookies are
  emptied, `state.json` becomes `state-abandoned-<date>.json`, and `backups/`
  and the log are untouched.
- With an earlier attempt that had moved an old site and filled the database,
  the tool lists both and says it leaves them as they are.
- When the earlier attempt left an unfinished copy in a folder that held no
  site before, the tool offers to remove it right after "start again"; picking
  yes removed `wp-admin`, `wp-content`, `index.php` and `wp-config.php` and
  left `.well-known` in place. When the old site there had not been moved
  away yet, it does not offer this.
- The helper plugin installed by the earlier attempt, and its Migration Token
  ID, are carried over so the end of the new run still removes them.
- A damaged `state.json` with `--fresh` is set aside as
  `state-damaged-<date>.json` instead of stopping the run.
- `--fresh` with `--resume yes` is refused as contradictory.

The full Docker environment was not rebuilt for this change: starting fresh
only touches the tool's private folder before any site is contacted, and every
later stage is the same code a first run uses.


## 1.6.0: the original site's domain already points to this server

Checked with unit tests (`tests/test_pinning.py`: a real TLS server with a
certificate for one name only, reached at 127.0.0.1 through the Python client,
and through the PHP shim inside a small phar, with no proxy and no listening
socket) and in the Docker environment with the transfer engine built from
the v0.11.8 tag:

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 30 | `src-a.test` resolves to the destination web server (as on the real server), the tool runs in `~/www/src-a.test/public_html` and keeps the address | `30-domain-points-here.txt` | Pass. Before logging in the tool explains that src-a.test leads back to this server and asks for the old server's IP. Typing the destination's own IP is refused ("I don't see a WordPress site there"); the source's IP is accepted. Login, helper plugin, download and tidying up all reach the source; the copy has the source's posts. Public DNS was blocked on the test machine, so no suggestion was shown. |
| 31 | Same, unattended, `WPMIGRATE_SOURCE_IP` given | `31-domain-points-here-unattended.txt` | Pass, no questions. The summary says this server already sends the domain to itself. |
| 32 | Same, unattended, no IP given | `32-domain-points-here-unattended-no-ip.txt` | Stops before logging in and names `--source-ip` / `WPMIGRATE_SOURCE_IP`. |
| 1 | A normal copy (address resolves to the source) | not kept | Pass, no new question; the log shows the check found the address elsewhere. |
| 33 | The folder already holds a WordPress copy that answers for src-a.test (Niko's real case, where the first 1.6.0 build logged in to the new server's copy) | `33-earlier-copy-in-folder.txt` | Pass. The tool says the address is answered by the WordPress site in this folder, defaults to "On the old server", takes the IP and logs in to the real source. |

The first 1.6.0 build sent the transfer engine through a local proxy. On
SiteGround, `listen()` is refused ("Operation not permitted"), so it crashed.
The transfer engine is now pinned without any socket: a PHP shim loaded before
reprint.phar adds `CURLOPT_RESOLVE` to every curl handle (it rewrites
`curl_init(` while PHP includes the archive's files). Scenario 30 was run again
with it and passed, and the transfer engine printed nothing on stderr. An
unexpected error now ends with a short message and the details go to the log,
instead of a Python traceback.

Not tested: the public-DNS suggestion against the real resolvers (blocked on
the test machine; unit tests cover the choice), and IPv6-only old servers.

## 1.6.4: the Reprint plugin is always removed from the original site

Niko asked that the plugin never stays behind. Before, it was removed only
when this run had installed it; a plugin left by an earlier attempt (or added by
hand on the manual route) stayed. Now tidying up always deactivates and deletes
it, finding it on the Plugins screen when the run didn't record it, and the
manual steps always include removing it.

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 34 | Reprint already active on the source before the run, domain pointing here (scenario 30's answers) | `34-plugin-already-there-removed.txt` | Pass. "The transfer plugin is already active", and at the end "Removed the helper plugin from your original site"; `wp plugin list` on the source no longer shows reprint. |

## 1.6.6: checking that the IP addresses are the right servers

- **The old server's IP** that is typed in (or given with `--source-ip`) must
  pass three checks before it is used. First, it is not this server: not one
  of its network addresses or its host name's address, and it does not serve
  the folder the tool runs in. That last check uses a random file put there,
  and it catches this server's public address behind NAT. Second, it has a
  valid HTTPS certificate for the domain. Third, a WordPress site answers there
  for the domain. Not covered: another server that also holds a valid
  certificate and a copy of the site, for example a second copy elsewhere.
- **The hosts-file line** in the summary now uses an IP only when a random file
  put in the copy's folder comes back from it. A WordPress answer alone could
  come from the old server. The old server's IP is never used, and the address
  this server itself resolves the domain to is tried as well.

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 35 | Domain points here, Reprint already active on the source, two plugin .zip files to install; first the destination's IP is typed, then the source's | `35-full-check-domain-points-here.txt` | Pass. "172.30.0.20 is this server's own address" (found through the folder check, as on shared hosting), then 172.30.0.31 is accepted with the three checks named. Both plugins are active on the copy, Reprint is gone from the source, and the hosts line is `172.30.0.20 src-a.test www.src-a.test`, the server that serves the copy. |
| 36 | Unattended, no `--install-plugins`, so the built-in list is used | `36-unattended-built-in-plugins.txt` | The list is announced and installing is tried. The test machine cannot reach wordpress.org, so each plugin is reported as not in place, with the `wp plugin install` command to run. The copy still finishes. |

## 1.6.8: the old server's IP, checked against the right site

Niko's second site (integrawindows.co.uk) on 1.6.7 got no suggested IP, and
the check accepted an address typed in from the first site. Two problems:

- **No suggestion.** Public DNS already pointed the domain to the new server,
  so there was nothing to suggest. Now the tool also asks public DNS for the
  names that usually stay with the old host (mail, webmail, ftp, cpanel,
  smtp, imap and the domain's MX servers). It also remembers old-server
  addresses that worked for earlier copies on this server
  (`~/.wpmigrate/old-servers.json`). A candidate is offered only after it
  passes every check below.
- **Too lenient.** A server that answered with any WordPress site and held a
  valid certificate for the name passed. The answering WordPress site must now
  link to the domain itself (its home and REST API links). Otherwise it is
  refused: "answers with a different WordPress site (other-domain), not
  this-domain".
- **Hosts-file line.** 1.6.6 had also started trying the address the domain
  resolves to on this server, which breaks the rule from 1.3.7/1.3.8. The line
  again uses only this server's own address (`dig +short $(hostname)`) and never
  the old server's.

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 35 | Same as before, run again on 1.6.8 | `35-full-check-domain-points-here.txt` | Pass. The address 172.30.0.31 is remembered. The hosts line shows `<this server's IP>` because the test machine's host name has no public address (the rule from 1.3.8). |
| 37 | A second site (src-b.test) whose domain also points here, right after 35 | `37-second-site-other-old-server.txt` | Pass. The remembered 172.30.0.31 is not suggested, because it serves src-a.test. Typing it is refused with "answers with a different WordPress site (src-a.test), not src-b.test", and 172.30.0.32 is accepted. |

## 1.7.0: checking that the copy works

Niko's copy answered with error 500 because of a leftover
`wp-content/object-cache.php`. The new "check" stage (after the copy is in
place, before the old site is tidied up) sets aside drop-ins that cannot work
here, opens the home page and the login page on this server, tries without
each remaining drop-in if a page is broken, and reports what is still wrong
(exit 17; the next run checks again). Unit tests: `tests/test_health.py`.

Test setup: `e2e/env/leftover-cache.sh orphan|plugin|fatal|clean` puts
leftovers on src-a.test that work there and break the copy. The destination's
web server has no Redis extension, while the command-line PHP that runs
WP-CLI here does, as on many shared hosts.

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 38a | Before (1.6.8): `object-cache.php` from Redis Object Cache, whose plugin is not on the site and whose Redis server is not on this server | `38-before-leftover-object-cache.txt` | The problem: 1.6.8 stops with "WordPress does not start ... object-cache.php", exit 13, and https://dest.test answers 500. |
| 38 | Same, 1.7.0 | `38-leftover-object-cache.txt` | Pass. "I set aside the leftover wp-content/object-cache.php (Redis Object Cache), because its plugin is not on the copy." WordPress starts, the check shows home page ✓ and login page ✓, the summary gives the file's new place and the `mv` command to put it back. curl: home page and sample page 200 with the right content. |
| 39 | A Redis drop-in whose plugin (stand-in `redis-cache`) is installed and active; only the web server's PHP lacks the extension, so WP-CLI starts WordPress but every page answers 500 | `39-object-cache-of-active-plugin.txt` | Pass. The drop-in is kept at first (its plugin is active). The check sees "critical error, HTTP 500", sets the drop-in aside, sees the site work, keeps it aside and says to check the plugin's cache settings. curl: 200. |
| 40a | A must-use plugin that stops every web page on the copy (no drop-in involved) | `40a-copy-not-working.txt` | Pass. "Your copy does not work yet": home page and login page, critical error (HTTP 500), and "PHP says: Fatal error: Uncaught Error: Call to undefined function wpm_function_from_a_missing_library() in .../wpm-web-only-fatal.php:4" (asked with the token, wp-config.php restored byte for byte). The summary headline is red, exit code 17. |
| 40b | The plugin removed from the copy, tool run again | `40b-check-again-after-fix.txt` | Pass. "Continue where we left off" goes straight to the check: home page ✓, login page ✓, "It is live now", exit 0. |
| 1, 6, 9, 20 | Clean copy, keep old site, subfolder, plugins (regression) | `01-clean.txt`, `06-keep.txt`, `09-subfolder.txt`, `20-plugins.txt` | Pass on 1.7.0, each with "Your copy opens without errors: home page ✓, login page ✓". The check took 0.1 s or less. In 01 (no `--server-ip`), the copy is found at the address the domain leads to, proven by the random file. |

### Comparing with the original, and clearing caches first (also 1.7.0)

Niko asked for a check on how the site looks next to the original (a page can
answer 200 and still be blank), with a small tolerance, after clearing the
caches of caching plugins and page builders. Unit tests: `CompareTests`,
`CacheScriptTests` and the comparison cases in `SiteCheckTests`.

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 41 | Every page of the copy answers 200 with only an empty frame (`leftover-cache.sh blank`) | `41-blank-looking-copy.txt` | Pass. "The home page, /reviews/, /hello-from-source-a/ and /hello-world/: it looks blank or nearly empty next to the original (HTTP 200)" (103 bytes against about 21,000, no text against 44 to 181 characters), with the page-builder hint. Exit 17. |
| 42 | A stand-in page builder keeps generated CSS with the old address in `wp-content/et-cache` (`leftover-cache.sh builder`) | `42-page-builder-cache-cleared.txt` | Pass. "Cleared the copy's caches (Divi)": the builder's clearing call ran on the copy and its CSS files were removed. 4 pages compared, the same as the original. |
| 1, 6, 9, 20, 38, 39, 40 | Run again with the comparison | the same transcripts | Pass. "It looks the same as your original site (4 page(s) compared)" in each; 40a still exit 17 with "PHP says", 40b exit 0. Clearing caches takes about 1 s, the comparison under 1 s. |

## 1.8.0: signing in through the browser

Test fixture `e2e/env/test-login-guard.php` (a must-use plugin on src-a.test)
stands in for a CAPTCHA plugin (`captcha`: reCAPTCHA box on the login form,
every form login refused) or a two-step login plugin (`2fa`: a correct
password leads to a code screen that accepts no code). `e2e/env/browser-session.sh`
makes a real WordPress session for admin in the source container, as a person
signing in in the browser would, and writes it as a Chrome "Copy as cURL"
command (bash or cmd flavour). `drive.py` pastes it with `send_file`, as a
terminal paste. Unit tests: `tests/test_browser_session.py` (bash, cmd,
PowerShell, Firefox and plain Cookie pastes; wrong site; rejected sign-in;
sign-out; hidden multi-line reading in a real pseudo-terminal, including a
6,000-character line).

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 43 | Login page has a CAPTCHA; the person pastes a bash Copy as cURL | `43-captcha-browser-sign-in.txt` | Pass. "The login page of your original site asks for a CAPTCHA", then the four browser steps; after the paste "Signed in to your original site with your browser's sign-in." The copy finished (exit 0). At cleanup "Signed out of your original site, so the browser sign-in you pasted no longer works". Afterwards the pasted cookies get 302 to wp-login.php (reauth=1); no cookie value is in ~/.wpmigrate or the transcript. |
| 44 | Two-step login after a correct password; the person pastes a Windows cmd Copy as cURL | `44-two-step-browser-sign-in-cmd.txt` | Pass. "The administrator account uses two-step login", the paste is accepted, the copy finishes and the session is signed out (exit 0). |
| 45 | CAPTCHA, and the person presses Enter without pasting | `45-captcha-enter-for-manual.txt` | Pass. "You chose to do the steps on your original site by hand; the instructions follow." and the usual manual steps with the Migration Token appear. |

## 1.8.1: when wordpress.org refuses the server

On a real server the download of `reprint.phar` from plugins.svn.wordpress.org
got HTTP 403, while the same address worked from the test machine. The tool now
falls back to the official GitHub release. Checked on 2026-12-25:

- The wordpress.org file and the GitHub release file (v0.11.13) have the same
  SHA-256, and it starts on PHP 8.6.1 through the tool's launcher, with and
  without a pinned address.
- With the wordpress.org address answering 403, the tool downloaded the GitHub
  file and carried on.
- `--reprint-phar` pointing at a folder is explained, and the tool no longer
  advises deleting a path the person gave.

Not tested: a full migration with v0.11.13 (the scenarios used v0.11.8), and the
download from the server that got the 403.

## 1.8.2: .htaccess rules and a more reliable check

Checked on 2026-12-25 with transfer engine v0.11.13, WordPress 7.2 and the real
sg-cachepress and sg-security plugins (installed from their wordpress.org zips).

| # | Scenario | Transcript | Result |
|---|---|---|---|
| 46 before (1.8.1) | The original has no `.htaccess` (its server sends every address to WordPress, as nginx does); the two plugins are installed on the copy | `46-before-no-htaccess-on-source.txt` | The problem. The plugins make an `.htaccess` with only their own rules, readable only by the account (0600). Every page answers 403, yet the run ends with "All done" and exit 0. Without the plugins there is no `.htaccess`, inner pages answer 404, and the check blames the PHP version. |
| 46 | Same, 1.8.2 | `46-no-htaccess-on-source.txt` | Pass. `.htaccess` has the plugins' and WordPress's rules and is readable; home, inner and login page answer 200, an unknown address 404. |
| 47 | An `.htaccess` with a redirect is already in the folder and the person leaves it | `47-own-htaccess-left-in-folder.txt` | Pass. Its redirect still works, WordPress's rules are added, and the original's file is kept in the private folder. |
| 48 | `--check` on the broken 1.8.1 copy from "46 before" | `48-check-repairs-earlier-copy.txt` | Pass. Rules added, permissions corrected, all pages 200 (403 before). |
| 49 | `--check` where the web server ignores `.htaccess` | `49-check-server-ignores-htaccess.txt` | Pass. Exit 17, and the advice is about `.htaccess`, not PHP. |

Run again with 1.8.2, same result as before: 01, 06 (its old site had no
`.htaccess`; its inner page now opens), 09, 39, 40a, 40b, 41.

Not tested: SiteGround's own servers, multisite, and an original that keeps
WordPress in its own folder (for multisite only the text of the rules is unit tested).
