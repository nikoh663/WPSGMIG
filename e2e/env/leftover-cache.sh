#!/usr/bin/env bash
# Puts leftovers on source A that work there but break the copy's web pages.
#   leftover-cache.sh orphan     object-cache.php from Redis Object Cache, whose plugin is not on the site;
#                                off the old server it connects to a Redis server that is not there, so
#                                WordPress does not start at all (also not from WP-CLI)
#   leftover-cache.sh plugin     a drop-in that only needs the Redis extension, with a stand-in
#                                "redis-cache" plugin installed and active: WP-CLI here has the
#                                extension, the destination's web server does not, so only web pages fail
#   leftover-cache.sh fatal      a must-use plugin that stops every web page on the copy (no drop-in involved)
#   leftover-cache.sh clean      removes all of the above
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
C=wpm-src-a
W="docker exec -u www-data $C wp"
docker exec $C sh -c 'rm -f /var/www/html/wp-content/object-cache.php /var/www/html/wp-content/mu-plugins/wpm-web-only-fatal.php'
$W plugin deactivate redis-cache >/dev/null 2>&1 || true
$W plugin delete redis-cache >/dev/null 2>&1 || true
case "${1:-}" in
  orphan|plugin)
    cat > /tmp/object-cache.php <<'PHP'
<?php
/**
 * Plugin Name: Redis Object Cache Drop-In
 * Plugin URI: https://wordpress.org/plugins/redis-cache/
 * Author: Till Krüss
 * (Test stand-in: on the old server the cache works; elsewhere it needs the Redis extension.)
 */
if ( ! file_exists( '/var/www/html/wp-config.php' ) ) {
    $wpm_redis = new Redis();
    if ( WPM_CONNECT ) { $wpm_redis->connect( '127.0.0.1', 6379 ); }
}
require_once ABSPATH . WPINC . '/cache.php';
PHP
    connect=true; [ "$1" = plugin ] && connect=false
    sed -i "s/WPM_CONNECT/$connect/" /tmp/object-cache.php
    docker cp /tmp/object-cache.php $C:/var/www/html/wp-content/object-cache.php
    docker exec $C chown www-data:www-data /var/www/html/wp-content/object-cache.php
    if [ "$1" = plugin ]; then
      docker cp "$HERE/plugins/redis-cache.zip" $C:/tmp/redis-cache.zip
      $W plugin install /tmp/redis-cache.zip --activate >/dev/null
    fi ;;
  fatal)
    cat > /tmp/wpm-web-only-fatal.php <<'PHP'
<?php
// Test stand-in for a plugin that breaks on the new server's web PHP only.
if ( PHP_SAPI !== 'cli' && ! file_exists( '/var/www/html/wp-config.php' ) ) {
    wpm_function_from_a_missing_library();
}
PHP
    docker cp /tmp/wpm-web-only-fatal.php $C:/var/www/html/wp-content/mu-plugins/wpm-web-only-fatal.php ;;
  clean) ;;
  *) echo "usage: $0 orphan|plugin|fatal|clean" >&2; exit 2 ;;
esac
echo "leftovers on source A: ${1}"
