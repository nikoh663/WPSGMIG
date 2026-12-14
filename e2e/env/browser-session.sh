#!/usr/bin/env bash
# Test harness only: what a person gets from "Copy as cURL" after signing in
# to SITE (src-a.test) in their browser. Makes a real WordPress session for
# "admin" on the source container and writes a Chrome-style curl command to OUT.
#   browser-session.sh SITE OUT [bash|cmd]
set -euo pipefail
site=$1 out=$2 flavour=${3:-bash}
c=wpm-src-${site:4:1}
read -r sec_name sec logged_name logged <<<"$(docker exec -u www-data $c wp eval '
$u = get_user_by("login", "admin"); $exp = time() + 2 * DAY_IN_SECONDS;
$token = WP_Session_Tokens::get_instance($u->ID)->create($exp);
echo SECURE_AUTH_COOKIE, " ", wp_generate_auth_cookie($u->ID, $exp, "secure_auth", $token), " ",
     LOGGED_IN_COOKIE, " ", wp_generate_auth_cookie($u->ID, $exp, "logged_in", $token);')"
ua='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
case $flavour in
bash) printf "curl 'https://%s/wp-admin/' \\\\\n  -H 'accept: text/html,application/xhtml+xml' \\\\\n  -b '_ga=GA1.1.123; wp-settings-time-1=1700000000; %s=%s; %s=%s' \\\\\n  -H 'user-agent: %s'\n" \
      "$site" "$sec_name" "${sec//|/%7C}" "$logged_name" "${logged//|/%7C}" "$ua" > "$out" ;;
cmd)  printf 'curl ^"https://%s/wp-admin/^" ^\n  -H ^"accept: text/html^" ^\n  -b ^"%s=%s; %s=%s^" ^\n  -H ^"user-agent: %s^"\n' \
      "$site" "$sec_name" "${sec//|/^%7C}" "$logged_name" "${logged//|/^%7C}" "$ua" > "$out" ;;
esac
chmod 644 "$out"
