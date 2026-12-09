#!/usr/bin/env bash
# A third source site, src-c.test, whose database runs on MySQL 8.0 (the
# destination database is MariaDB 10.11). Run after setup.sh and seed-sources.sh.
# Its database has what MySQL 8 dumps typically carry and MariaDB refuses:
#   - a plugin table created with the server default utf8mb4_0900_ai_ci and a
#     column with utf8mb4_0900_as_cs,
#   - a view and a trigger with DEFINER=`root`@`%` (a user that does not exist
#     for the copy). The transfer engine copies neither views nor triggers, so
#     these show up only in a dump made with mysqldump (scenario 23).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
NET=wpmnet
docker rm -f wpm-src-db8 >/dev/null 2>&1 || true
docker run -d --name wpm-src-db8 --network $NET --ip 172.30.0.13 -e MYSQL_ROOT_PASSWORD=rootpw -e MYSQL_ROOT_HOST=% \
  mysql:8.0 --default-authentication-plugin=mysql_native_password >/dev/null
for i in $(seq 1 60); do docker exec wpm-src-db8 mysql -uroot -prootpw -e "SELECT 1" >/dev/null 2>&1 && break; sleep 2; done
docker exec wpm-src-db8 mysql -uroot -prootpw -e "CREATE DATABASE IF NOT EXISTS src_c" 2>/dev/null

docker rm -f wpm-src-c >/dev/null 2>&1 || true
docker run -d --name wpm-src-c --network $NET --ip 172.30.0.33 \
  -v "$HERE/certs:/certs:ro" -v /opt/wpm-fixtures:/fixtures:ro \
  -v "$HERE/source-ssl.conf:/etc/apache2/sites-enabled/source-ssl.conf:ro" \
  -v /opt/wpm-fixtures/alias.conf:/etc/apache2/conf-enabled/fixture-alias.conf:ro \
  -e WORDPRESS_DB_HOST=172.30.0.13 -e WORDPRESS_DB_USER=root -e WORDPRESS_DB_PASSWORD=rootpw -e WORDPRESS_DB_NAME=src_c \
  wordpress:php8.2-apache sh -c 'a2enmod ssl >/dev/null && docker-entrypoint.sh apache2-foreground' >/dev/null
sed -i '/src-c.test # wpm-test$/d' /etc/hosts
echo "172.30.0.33 src-c.test # wpm-test" >> /etc/hosts
sleep 8

c=wpm-src-c
docker cp /opt/wpm-ref/wp-cli.phar $c:/usr/local/bin/wp
docker exec $c chmod +x /usr/local/bin/wp
W="docker exec -u www-data $c wp"
for i in $(seq 1 30); do docker exec $c test -f /var/www/html/wp-settings.php && break; sleep 2; done
docker exec -u www-data $c sh -c "rm -f wp-config.php && wp config create --dbname=src_c --dbuser=root --dbpass=rootpw --dbhost=172.30.0.13 --skip-check" >/dev/null
$W core is-installed 2>/dev/null || $W core install --url=https://src-c.test --title="Source Site C" \
    --admin_user=admin --admin_password='Corr3ct-Horse!' --admin_email=admin@example.invalid --skip-email
docker exec $c mkdir -p /var/www/html/wp-content/mu-plugins
docker cp "$HERE/test-plugin-source.php" $c:/var/www/html/wp-content/mu-plugins/test-plugin-source.php
docker exec $c chown -R www-data:www-data /var/www/html/wp-content
docker cp "$HERE/htaccess-wp" $c:/var/www/html/.htaccess && docker exec $c chown www-data /var/www/html/.htaccess
$W rewrite structure '/%postname%/' --hard >/dev/null
$W post create --post_status=publish --post_title="Hello from source C" \
    --post_content="<p>Migrated content marker SRC-C-7731. Link: <a href=\"https://src-c.test/sample-page/\">sample</a></p>" >/dev/null
docker exec -u www-data $c sh -c "mkdir -p wp-content/themes/marker-theme && printf '/*\nTheme Name: Marker Theme\n*/\n' > wp-content/themes/marker-theme/style.css && printf '<?php wp_head(); ?><h1><?php bloginfo(\"name\"); ?></h1><?php while(have_posts()){the_post(); the_title(\"<h2>\",\"</h2>\"); the_content();} wp_footer();' > wp-content/themes/marker-theme/index.php"
$W theme activate marker-theme >/dev/null
docker exec wpm-src-db8 mysql -uroot -prootpw src_c -e "
  CREATE TABLE IF NOT EXISTS wp_mysql8_log (id int NOT NULL PRIMARY KEY, msg varchar(100), code varchar(20) COLLATE utf8mb4_0900_as_cs);
  INSERT IGNORE INTO wp_mysql8_log VALUES (1, 'MYSQL8-ROW-4410 COLLATE utf8mb4_0900_ai_ci stays as text', 'AbC');
  CREATE OR REPLACE DEFINER='root'@'%' SQL SECURITY DEFINER VIEW wp_recent_posts AS SELECT ID, post_title FROM wp_posts WHERE post_status = 'publish';
  SELECT TABLE_NAME, TABLE_COLLATION FROM information_schema.TABLES WHERE TABLE_SCHEMA='src_c' AND TABLE_NAME LIKE 'wp_mysql8%';
  SELECT TABLE_NAME, DEFINER FROM information_schema.VIEWS WHERE TABLE_SCHEMA='src_c';" 2>/dev/null
# A trigger with a body, as mysqldump writes it between DELIMITER lines.
docker exec -i wpm-src-db8 mysql -uroot -prootpw src_c 2>/dev/null <<'SQL'
CREATE TABLE IF NOT EXISTS wp_mysql8_audit (id int AUTO_INCREMENT PRIMARY KEY, note varchar(100));
DROP TRIGGER IF EXISTS wp_mysql8_log_audit;
DELIMITER //
CREATE DEFINER='root'@'%' TRIGGER wp_mysql8_log_audit AFTER INSERT ON wp_mysql8_log FOR EACH ROW BEGIN INSERT INTO wp_mysql8_audit (note) VALUES (CONCAT('added ', NEW.id)); END//
DELIMITER ;
SQL
echo "src-c.test (MySQL 8.0) ready"
