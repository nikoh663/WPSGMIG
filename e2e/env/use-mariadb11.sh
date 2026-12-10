#!/usr/bin/env bash
# Point src-c.test at its MariaDB 11.4 database (on) or back at MySQL 8 (off).
if [ "$1" = on ]; then H=172.30.0.14 D=src_c11; else H=172.30.0.13 D=src_c; fi
docker exec -u www-data wpm-src-c wp config set DB_HOST $H >/dev/null
docker exec -u www-data wpm-src-c wp config set DB_NAME $D >/dev/null
docker exec -u www-data wpm-src-c wp option get home
