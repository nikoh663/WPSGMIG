# wpmigrate

Copies a WordPress site onto the server you run it on. You only need the
address of the old site and an administrator login for it. It uses
[Reprint](https://wordpress.org/plugins/reprint/) to do the transfer.

## Run it

Open SSH on the server, and run this one line. Change the folder to the one the
site should live in:

```
cd ~/www/example.com/public_html && curl -fsSLo ~/wpmigrate.pyz https://raw.githubusercontent.com/nikoh663/WPSGMIG/main/dist/wpmigrate.pyz && python3 ~/wpmigrate.pyz
```

It downloads the tool to your home folder (not the site folder), then starts it.
If `curl` is missing, use `wget -qO ~/wpmigrate.pyz` with the same address.

![wpmigrate downloading a site](docs/screenshot-progress.png)

Then answer the questions. You can press Ctrl+C at any time, or lose the SSH
connection, and run the same command again later: it continues where it stopped.

It needs Python 3.10 or newer and PHP 7.4 or newer on the command line (8.2 or
newer is recommended) with the curl, hash, json, mbstring, mysqli, openssl, PDO, Phar and zlib
extensions (all common on hosting). It runs as your normal hosting user and does not need root.

## What it does

1. Asks for the old site's address, the admin username and password, and the
   address the copy will use. If you start it in a folder such as
   `example.com/public_html/new`, it suggests `https://example.com/new`.
   Otherwise it suggests the same address as the old site.
2. Checks this server: Python, a suitable PHP, disk space, and Reprint. If no
   `reprint.phar` is given with `--reprint-phar`, it downloads the official one
   from wordpress.org, or from the project's GitHub release if wordpress.org
   refuses this server.
3. Logs in to the old site's wp-admin like a browser would. It stops after 3
   wrong tries so the account is not locked.
4. Installs and activates the Reprint plugin on the old site, unless it is
   already there.
5. Authorizes this server on the old site with a Migration Token, or with a
   connection token where the site uses those.
6. Measures the site and shows the size of the files and of the database
   separately, then downloads both. It resumes if it is interrupted.
   - Backup archives made by All-in-One WP Migration, UpdraftPlus, Duplicator,
     BackWPup, WPvivid, BackupBuddy and similar plugins are never copied, and
     neither are cache and log files. The transfer engine always skips them and
     has no way to bring them along. The tool tells you which backup plugins it
     can see and roughly how much space these take on the old site (from the
     site's own Site Health numbers), so you can download a backup from the
     plugin's screen if you need one.
   - It also looks for other leftover backups: backup folders, database dumps
     and large archives next to WordPress. It lists them with their sizes and
     asks whether to copy none of them (the default), all of them, or the
     ones you pick by number (`--skip-backups yes|no` answers none or all in
     advance). Nothing is deleted on the old site.
7. Sets up the destination:
   - which folder (press Enter for the current one, or type a subfolder such as
     `blog`);
   - what to do with a WordPress site already in that folder (remove it, keep it
     at `old.<domain>`, or cancel);
   - the database details (the host is `localhost` unless you pass
     `--db-host`; if connecting fails you can type the details again, change
     the host, or stop);
   - what to do with files that are not part of WordPress: move them to a
     backup folder, to the kept old site's folder, or to a folder you name;
     remove them; or leave them. Files the host puts there, such as
     `.well-known`, `cgi-bin` and `Default.html`, are left alone.
8. Imports the database, puts the files in place, writes `wp-config.php`, and
   checks that WordPress starts. See [The database import](#the-database-import)
   for what it changes in the database file first, and what happens when the
   import fails.
9. Removes this server's access and the Reprint plugin from the old site,
   also when the plugin was already there before the run.
10. Installs and activates the standard plugins on the copy once it works,
    the same as `wp plugin install <plugins> --activate`. The list is built
    in (`DEFAULT_PLUGINS` in `wpmigrate/constants.py`). During setup the tool
    shows it and asks "Install them?": Enter installs them, `n` leaves them
    out. `--install-plugins` gives another list for a run (`none` for none)
    and skips the question; an unattended run installs the standard ones.
    When you continue an attempt started with 1.4.3 or earlier, the tool
    asks again, because the choice saved then is not about this list.
    Each plugin's result is shown: installed and activated, already there
    (and now active), or not installed, with the command to retry.
11. Checks that the copy really works, the way a visitor sees it: it opens
    the home page and the login page on this server and looks for errors.
    Leftover cache files that would break the site (such as an
    `object-cache.php` whose plugin or cache server is not here) are set
    aside first. See [Checking that the copy works](#checking-that-the-copy-works).
12. Prints a summary of what to check next, and where the time went. It ends
    with a hosts-file line in yellow, such as
    `203.0.113.10 example.com www.example.com`, so you can see the copy on
    this server before switching DNS. It finds this server's IP address
    itself, the same way as `dig +short $(hostname)`, and checks that the
    web server at that address answers for the site. `--server-ip` sets the
    address by hand.

If any step on the old site fails (steps 3 to 5), for example because the host
does not allow installing plugins, or there is a CAPTCHA or two-factor login, the
tool prints the Migration Token and click-by-click steps for you to do in a
browser. It waits for you, then continues. `--manual` goes straight to that.

It never tries to get around a CAPTCHA, two-factor login or bot check.

## Options

No options are needed. They exist for scripted runs, or to answer a question
in advance. Run `python3 wpmigrate.pyz --help` for the full list. Every option
can also be set as an environment variable, for example `WPMIGRATE_SOURCE` or
`WPMIGRATE_DB_NAME`.

Passwords are never options, so they never show up in the process list.
Type them when asked, or set `WPMIGRATE_ADMIN_PASSWORD` and
`WPMIGRATE_DB_PASSWORD`. The tool removes those from its environment as soon as
it has read them.

The standard plugins are installed on every copy unless you answer `n` when
the tool lists them. To
use other ones for a run, list their slugs (or .zip files) after
`--install-plugins`, separated by commas, or `none` for none:

```
python3 ~/wpmigrate.pyz --install-plugins akismet,wordfence
```

Set `WPMIGRATE_INSTALL_PLUGINS=...` in your shell profile to use another list
on every run. If an install fails, the copy is kept and the tool prints the
command to try again.

Example of a run with no questions:

```
WPMIGRATE_ADMIN_PASSWORD=... WPMIGRATE_DB_PASSWORD=... python3 ~/wpmigrate.pyz \
  --non-interactive --source https://example.com --user admin \
  --db-name site_db --db-user site_user --replace-tables
```

## When the domain already points to this server

Sometimes the original site's address leads back to this server: the domain's
DNS was switched early, or the new host's own DNS answers for the domain
(even after you changed its A records back to the old IP). You may be using a
hosts file on your computer to see the old site. The tool would then be
talking to itself.

Before it logs in, the tool checks where the address leads. It puts a small
random file in the folder you started it in and asks for it at the original
site's address, and it compares the address the domain resolves to with this
server's own addresses. If the address leads back here, it says so and asks
for the IP address of the old server. It asks public DNS (Cloudflare and
Google) for a suggestion and offers it when a WordPress site answers there
with a valid certificate for the domain. Every IP you type is checked the
same way before it is used.

From then on, every request for the original site (logging in, the helper
plugin, the download, and tidying up at the end) goes to that IP, still using
the domain name, so HTTPS works as usual. Nothing on the domain's DNS needs to
change. The address is remembered when you run the tool again.

For runs without questions, give the address with `--source-ip=IP` or
`WPMIGRATE_SOURCE_IP`. If the original site is on this same server (copying
within one hosting account), nothing changes; when the tool cannot tell, it
asks once, and the default is to carry on as usual.

## Starting again from scratch

When a copy stops part of the way (an error, Ctrl+C, a dropped connection),
running the tool again picks up where it stopped. It asks first:

```
? You started copying https://example.com from this folder earlier, and it
  did not finish. What would you like to do?
  1. Continue where we left off.  (default)
  2. Start again from the very beginning, and forget everything from the
     earlier attempt.
  3. Copy a different site.
```

To start fresh without being asked, run it with `--fresh` (or set
`WPMIGRATE_FRESH=1`). Without `--source` it suggests the site from the last
attempt; press Enter to copy that one again.

Starting fresh forgets the tool's own records of the earlier attempt: every
answer, the progress, the download, the transfer engine's working folder, the
login cookies and the downloaded tools. The old `state.json` is kept as
`state-abandoned-<date>.json` for reference, and the log and any backups of
moved files stay where they are.

If the earlier attempt left an unfinished copy in the site's folder, the
tool offers right away to remove it so you start with a clean folder. It only
offers this when those WordPress files can only have come from the copy (the
folder was empty of WordPress before, or the site that was there had been
moved or removed); other files in the folder always stay. Say no, and it asks
about the folder again later, as with any site already there.

Nothing else the earlier attempt did is undone. If it had moved an old site
to `old.<domain>`, moved other files to a backup, or filled the database, the
tool lists that and leaves it (the new import replaces the database tables).

On your original site, the helper plugin and the earlier attempt's access are
still removed at the end, even though the rest was forgotten.

## The database import

Before importing, the tool checks the database file against the database
server here and fixes what would stop the import. It says what it changed:

- **Collations and character sets this server does not have.** A site from
  MySQL 8 often has tables with `utf8mb4_0900_ai_ci`, which MariaDB and
  MySQL 5.7 refuse ("Unknown collation"). They become the closest collation
  the server has: `utf8mb4_unicode_520_ci` (or `utf8mb4_unicode_ci`,
  `utf8mb4_general_ci`) for case-insensitive ones, `utf8mb4_bin` for
  case-sensitive ones. MariaDB 10.10 and later name their collations
  `utf8mb4_uca1400_ai_ci` and `utf8mb3_uca1400_ai_ci`, which MySQL does not
  know; they become `utf8mb4_unicode_520_ci` and `utf8mb3_unicode_520_ci`
  (or `utf8_unicode_ci` on MySQL 5.7). `utf8mb3` on servers that only know
  `utf8` is handled the same way.
  The tool asks the server which ones it has, so nothing is changed that
  already works.
- **`CREATE DATABASE`, `ALTER DATABASE`, `DROP DATABASE` and `USE`** are left
  out. The copy always goes into the database you chose.
- **`DEFINER=user@host`** on views, triggers, stored routines and events
  becomes `DEFINER=CURRENT_USER`, the database user of the copy. Creating them
  for another user needs privileges a hosting account does not have.
- From files made with mysqldump or phpMyAdmin also: `LOCK TABLES`, and the
  replication settings `SQL_LOG_BIN` and `GTID_PURGED`, which only an
  administrator may set. Triggers and routines written between `DELIMITER`
  lines are added after the tables.

Only statements that define things are looked at, and only outside quoted
text: the rows (posts, options and so on) are never changed. The transfer
engine copies tables only, not views or triggers, so the definer fix matters
for a file you supply yourself.

**When the import still fails**, the tool shows what the database server
said, what it means in plain words, the line in the file with the lines
around it, and what usually fixes it. It saves the database (with its own
fixes already in it) as `~/.wpmigrate/sites/<site>/database-to-fix.sql` and
prints the commands to edit it on the server (`nano +<line> ...`) or to
download it (`scp ...`). Then it asks:

1. **Import a fixed copy.** Give the path of the fixed file; Enter takes
   `database-to-fix.sql`, so you can fix it in place from another terminal.
   A `.sql` or `.sql.gz` file works, also one exported with phpMyAdmin or
   mysqldump. It is checked and fixed the same way, imported from the start,
   and the old address in it is changed to the new one afterwards.
2. **Try the same import again**, for example after changing something in
   your hosting panel.
3. **Stop here.** Run the tool again when the file is fixed: it shows the
   problem again and asks the same question. Everything else is kept.

`--db-file PATH` imports that file instead of the downloaded database, also
in an unattended run (`--non-interactive` stops with the explanation instead
of asking).

## Checking that the copy works

WordPress loads a few "drop-in" files from `wp-content` on every request,
before any plugin: `object-cache.php`, `advanced-cache.php` and `db.php`.
Caching plugins (Redis Object Cache, Object Cache Pro, W3 Total Cache,
LiteSpeed Cache, WP Rocket, SiteGround Speed Optimizer and others) and some
managed hosts write them. When one is copied to a server where its plugin or
its cache server (Redis, Memcached) is missing, every page answers with error
500, often while WP-CLI still works. So, after the files are in place:

1. **Leftovers are set aside before WordPress is started.** A drop-in is set
   aside when its plugin is not on the copy or is switched off, when it loads
   code from a plugin folder that is not there, or when it came from the old
   host (WP Engine, Kinsta, Pressable, GoDaddy and similar). A `.maintenance`
   file left by an update that was running during the copy is set aside too.
   If WordPress still does not start, the remaining drop-ins are tried one at
   a time.
2. **The copy's caches are cleared** with WordPress and its plugins loaded, so
   the check sees what a first visitor sees: the object cache, transients,
   caching plugins (WP Rocket, W3 Total Cache, LiteSpeed Cache, WP Super
   Cache, WP Fastest Cache, SiteGround Speed Optimizer, WP-Optimize,
   Autoptimize, Hummingbird, Cache Enabler, Comet Cache, Breeze, Swift
   Performance, Perfmatters, FlyingPress, Nginx Helper, Powered Cache) and the
   generated CSS of page builders (Elementor, Divi, WPBakery, Beaver Builder,
   Avada, Oxygen, Bricks, Spectra). A plugin that is not installed is
   skipped. The original site is never touched. The list is `CLEARERS` in
   `wpmigrate/engine/caches.py`.
   Then **WordPress's rules are added to `.htaccess`** when they are missing
   (they are also added right after the files are put in place). Without them
   only the home page opens. That happens when the original runs on nginx and
   has no `.htaccess`, when an `.htaccess` that was already in the folder was
   left there, or when a plugin made a file with only its own rules. All other
   lines stay as they are. An `.htaccess` the web server cannot read is made
   readable, because it blocks the whole site with error 403.
3. **The home page and the login page are opened** on this server, at its own
   address (proven by reading back a random file put in the site's folder), so
   this also works before the domain's DNS points here. Certificates are not
   checked for this. A server error (5xx), a PHP fatal or parse error, "Error
   establishing a database connection", maintenance mode, or a blank page
   counts as broken. A login page that a security plugin has hidden is fine.
   Up to three recently changed posts and pages are opened as well. Pages that
   are not found, refused, never answer or redirect in a circle count as broken
   too, each with its own advice. An error that the original site gives at the
   same address (a members-only page, a coming-soon page) does not count.
4. **The pages are compared with the original site.** The same pages are
   fetched from the original (at the old server's address when the domain
   already points here) and compared after the old address is replaced by the
   new one: visible text, HTML size, number of images and the title. Up to 10%
   difference counts as the same (dates, "latest posts", caching). A page with
   less than half of the original's text or size counts as broken, even with
   HTTP 200 (a blank page, or only the theme's frame). Smaller differences,
   PHP warnings printed on the page, missing images or another title are
   listed as pages to look at. The tolerances are at the end of
   `wpmigrate/engine/health.py`.
5. **If a page is broken**, the drop-ins that are still there are set aside
   one at a time; the one that fixes the site stays aside and the others go
   back. If its plugin is still active, the tool says to check its cache
   settings, because the plugin may write the file again.
6. **If the copy is still broken**, the tool asks PHP why: for a few seconds
   `wp-config.php` shows errors only to requests that carry a random token
   (visitors see the normal page), the broken pages are opened again, and
   `wp-config.php` is put back exactly as it was. It also reads new fatal
   errors from the usual error log files (`error_log`, `php_errorlog`,
   `wp-content/debug.log`). The error is shown with the next steps, the
   summary says "Your site has been copied, but it does not work yet", and the
   run ends with exit code 17. Fix the problem and run the tool again: it
   continues the same attempt and only checks again.

Nothing is deleted: set-aside files are moved to
`~/.wpmigrate/sites/<site>/set-aside/`, and the summary gives the `mv` command
that puts each one back.

### Checking or repairing a copy you already made

In the copied site's folder, run the tool with `--check`:

```
python3 wpmigrate.pyz --check
```

It clears the site's caches, adds WordPress's rules to `.htaccess` when they
are missing, sets aside leftover cache files as described above, and opens the
pages. It copies nothing and does not change the original site. The
`.htaccess` from before is kept in `~/.wpmigrate/checks/<site>/backups/`. The exit code is 0, or
17 when the site does not work (0 too when it could not be opened from this
server, which the tool then says). If the web server does not use `.htaccess` at
all (nginx, or `AllowOverride None`), the tool says so: only the host can
change that.

## Signing in when the login has a CAPTCHA or two-step login

Some sites protect their login page with a CAPTCHA, a two-step code or a
security plugin. The tool will never try to solve or get around those. Instead
it lets you sign in the normal way in your own browser and hand that sign-in
over, which takes about a minute:

1. Open your original site's wp-admin in your browser and sign in as usual.
2. Press F12 (Cmd+Option+I on a Mac) and choose the Network tab.
3. Reload the page, right-click the first request and choose
   **Copy → Copy as cURL** (bash, cmd and PowerShell all work).
4. Paste it into the tool when it asks. Nothing is shown while you paste.

From that paste the tool keeps only the site's cookies (tracking cookies are
dropped) and your browser's name, checks that the sign-in is an administrator
of the right site, and then carries on by itself: it installs, activates and
authorizes the helper plugin just as it does after a normal login.

How it is kept safe:

- The sign-in is used only for your original site. It is kept in the private
  cookie file of this copy (mode 0600), never in `state.json` or the log.
- When the copy is finished, the tool signs out of your original site.
  WordPress then forgets the session, so the pasted sign-in stops working
  (your browser is signed out there too). The cookie file is deleted.
- A paste copied from another site is refused.

If the whole site sits behind a bot check (Cloudflare's or the host's own),
those clearances are tied to your own internet connection, so this server
cannot use them. Pressing Enter without pasting, or three pastes that do not
work, takes you to the step-by-step instructions for doing it by hand, as
before.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Other error |
| 10 | Login to the old site failed |
| 11 | The old site has not authorized this server yet |
| 12 | The download failed (run again to continue) |
| 13 | Setting up the destination failed |
| 14 | Cancelled (Ctrl+C or a "cancel" answer) |
| 15 | This server is missing something (Python or PHP version, a PHP extension, Reprint) |
| 16 | Another run for the same site is still going |
| 17 | The copy is in place but does not open without errors (see the summary; run again to check again) |

## Where things are kept

Everything the tool keeps is in `~/.wpmigrate/sites/<site>/` (folders 0700,
files 0600), never in the website folder: saved progress (`state.json`), the
log, Reprint's working folder, the signing key, the download, and backups. The
tool writes no PHP files of its own into the website folder.

- **Passwords:** never written to the state file or the log, and removed from
  all log and error output.
- **After a successful copy:** the database dump, `database-to-fix.sql` and
  the login cookies are deleted, unless you pass `--keep-downloads`.
- **After the old site is tidied up:** Reprint's working folder and the
  download are deleted too, because Reprint's own state holds the database
  password in plain text.
- **Destructive steps:** removing or moving an existing site, or replacing
  database tables, each need their own confirmation. They are recorded so that a
  rerun never repeats one.
- **Running twice:** a lock stops two runs on the same site at once.
- **Starting fresh:** `--fresh` forgets only what is in this folder (see
  [Starting again from scratch](#starting-again-from-scratch)).

## How the files land in the folder (layout trade-off)

The spec asked for the layout to be chosen by testing. Three options were tried
on a test server set up like shared hosting: Apache with
`SymLinksIfOwnerMatch`, running as a different user than the site owner.

| Layout | Result | Trade-off |
|--------|--------|-----------|
| Symlinks into the download (Reprint `flat-docroot` default) | **Failed: every page answered 403.** | The download lives in the private 0700 folder, so the web server cannot follow the links. Making it readable would expose the SQL dump and the key. Removed from the tool. |
| Copy (`--file-layout copy`) | Works | Needs twice the disk space while it runs, and is slower. |
| Move (default) | Works | Fast and needs no extra space. The download is used up, so a fresh copy means downloading again (Reprint's state is deleted at the end anyway). |

The tool builds the standard layout with Reprint's `flat-docroot` in the
private folder. It then moves the real files (or copies them) into the website
folder, and sets folders to 0755 and files to 0644.

## Building from source

```
python3 tools/build_pyz.py      # writes dist/wpmigrate.pyz (commit it: the run command downloads it)
python3 -m unittest discover -s tests -t .
```

Only the Python standard library is used. The engine (`wpmigrate/engine`) has no
global state and never reads input itself. Questions go through a prompter
interface, progress goes out as events, and commands and files go through one
system interface. That means a web front end can drive it the same way the
command-line one (`wpmigrate/cli.py`) does.

`e2e/` holds the end-to-end test setup: Docker source sites, a destination web
server and databases, a pseudo-terminal driver, and the recorded output of each
scenario in `e2e/results/`. The driver's `run` steps act as the person or host in
a scenario, through a shell, and are not part of the tool.
