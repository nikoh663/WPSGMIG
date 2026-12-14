#!/usr/bin/env bash
# Puts leftovers on source A that work there but break the copy's web pages.
#   leftover-cache.sh orphan     object-cache.php from Redis Object Cache, whose plugin is not on the site;
#                                off the old server it connects to a Redis server that is not there, so
#                                WordPress does not start at all (also not from WP-CLI)
#   leftover-cache.sh plugin     a drop-in that only needs the Redis extension, with a stand-in
#                                "redis-cache" plugin installed and active: WP-CLI here has the
#                                extension, the destination's web server does not, so only web pages fail
#   leftover-cache.sh fatal      a must-use plugin that stops every web page on the copy (no drop-in involved)
#   leftover-cache.sh blank      a must-use plugin that makes every page on the copy an empty frame
#                                (HTTP 200, title only: what a page builder that fails to render shows)
#   leftover-cache.sh builder    a stand-in page builder whose generated CSS (wp-content/et-cache)
#                                holds the old address, cleared the way Divi clears it
#   leftover-cache.sh clean      removes all of the above
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
C=wpm-src-a
W="docker exec -u www-data $C wp"
docker exec $C sh -c 'rm -rf /var/www/html/wp-content/object-cache.php /var/www/html/wp-content/mu-plugins/wpm-web-only-fatal.php /var/www/html/wp-content/mu-plugins/wpm-blank-page.php /var/www/html/wp-content/et-cache'
$W plugin deactivate wpm-test-builder >/dev/null 2>&1 || true
$W plugin delete wpm-test-builder >/dev/null 2>&1 || true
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
  blank)
    cat > /tmp/wpm-blank-page.php <<'PHP'
<?php
// Test stand-in for a site whose pages render empty on the new server (HTTP 200).
add_action( 'template_redirect', function () {
    if ( ! file_exists( '/var/www/html/wp-config.php' ) ) {
        echo '<!DOCTYPE html><html><head><title>' . esc_html( get_bloginfo( 'name' ) ) . '</title></head><body><div id="page"></div></body></html>';
        exit;
    }
} );
PHP
    docker cp /tmp/wpm-blank-page.php $C:/var/www/html/wp-content/mu-plugins/wpm-blank-page.php ;;
  builder)
    docker cp "$HERE/plugins/wpm-test-builder.zip" $C:/tmp/wpm-test-builder.zip
    $W plugin install /tmp/wpm-test-builder.zip --activate >/dev/null
    docker exec -u www-data $C sh -c 'mkdir -p /var/www/html/wp-content/et-cache/1 && echo "body{background:url(https://src-a.test/bg.png)}" > /var/www/html/wp-content/et-cache/1/et-divi-dynamic.css' ;;
  clean) ;;
  *) echo "usage: $0 orphan|plugin|fatal|blank|builder|clean" >&2; exit 2 ;;
esac
echo "leftovers on source A: ${1}"
