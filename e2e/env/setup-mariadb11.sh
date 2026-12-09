#!/usr/bin/env bash
# A MariaDB 11.4 copy of src-c.test's database (run after setup-mysql8.sh).
# MariaDB 11 names its default collations utf8mb4_uca1400_ai_ci and
# utf8mb3_uca1400_ai_ci, which MariaDB 10 and MySQL do not know. The real
# import error that started version 1.4.0 was "Unknown collation:
# 'utf8mb3_uca1400_ai_ci'". Scenario 24 points src-c.test at this database:
#   use-mariadb11.sh on|off
set -euo pipefail
docker rm -f wpm-src-db11 >/dev/null 2>&1 || true
docker run -d --name wpm-src-db11 --network wpmnet --ip 172.30.0.14 -e MARIADB_ROOT_PASSWORD=rootpw mariadb:11.4 >/dev/null
for i in $(seq 1 60); do docker exec wpm-src-db11 mariadb -uroot -prootpw -e "SELECT 1" >/dev/null 2>&1 && break; sleep 2; done
docker exec wpm-src-db11 mariadb -uroot -prootpw -e "CREATE DATABASE src_c11"
# The WordPress tables, re-created with MariaDB 11's own default collation.
docker exec wpm-src-db8 mysqldump -uroot -prootpw --skip-triggers src_c 2>/dev/null \
  | sed -E 's/COLLATE[= ]utf8mb4_[a-z0-9_]+//g; s/DEFINER=`[^`]*`@`[^`]*`//g' \
  | docker exec -i wpm-src-db11 mariadb -uroot -prootpw src_c11
docker exec wpm-src-db11 mariadb -uroot -prootpw src_c11 -e "
  CREATE TABLE wp_mariadb11_log (id int PRIMARY KEY, msg varchar(100)) DEFAULT CHARSET=utf8mb3 COLLATE=utf8mb3_uca1400_ai_ci;
  INSERT INTO wp_mariadb11_log VALUES (1, 'MARIADB11-ROW-5520');
  SELECT TABLE_NAME, TABLE_COLLATION FROM information_schema.TABLES WHERE TABLE_SCHEMA='src_c11' AND TABLE_NAME IN ('wp_posts','wp_mariadb11_log');"
echo "wpm-src-db11 (MariaDB 11.4) ready"
