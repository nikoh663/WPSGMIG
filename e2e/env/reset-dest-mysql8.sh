#!/usr/bin/env bash
# An empty MySQL 8.0 destination database (172.30.0.15), like a host that runs
# MySQL instead of MariaDB. Used with --db-host=172.30.0.15 (scenario 24).
set -euo pipefail
if ! docker inspect wpm-dest-db8 >/dev/null 2>&1; then
  docker run -d --name wpm-dest-db8 --network wpmnet --ip 172.30.0.15 -e MYSQL_ROOT_PASSWORD=rootpw -e MYSQL_ROOT_HOST=% mysql:8.0 >/dev/null
  for i in $(seq 1 60); do docker exec wpm-dest-db8 mysql -uroot -prootpw -e "SELECT 1" >/dev/null 2>&1 && break; sleep 2; done
fi
docker exec wpm-dest-db8 mysql -uroot -prootpw -e "DROP DATABASE IF EXISTS site_new; CREATE DATABASE site_new;
  CREATE USER IF NOT EXISTS 'site_new'@'%' IDENTIFIED BY 'New-Db-Pass-1'; GRANT ALL ON site_new.* TO 'site_new'@'%'; FLUSH PRIVILEGES;" 2>/dev/null
echo "MySQL 8 destination database reset"
