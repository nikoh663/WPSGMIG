"""Clearing the copy's caches before it is checked.

A copy can carry cached pages, minified files and generated CSS from the old
site (or build them from stale data on the first visit). Page builders keep
generated CSS files with the old address in them. All of that is cleared on
the copy, with WordPress and its plugins loaded, before the pages are opened
and compared with the original. The original site is never touched.

Every call is guarded: a plugin that is not installed is skipped, and an
error in one plugin's clearing does not stop the others.
"""

from __future__ import annotations

import json

# (name shown to the person, PHP that clears it; runs only when the plugin is loaded)
CLEARERS: tuple[tuple[str, str], ...] = (
    # Page builders and themes with generated CSS/JS.
    ("Elementor", "if (class_exists('\\\\Elementor\\\\Plugin')) { \\Elementor\\Plugin::$instance->files_manager->clear_cache(); return true; }"),
    ("Divi", "if (class_exists('ET_Core_PageResource')) { ET_Core_PageResource::remove_static_resources('all', 'all'); if (function_exists('et_core_clear_wp_cache')) { et_core_clear_wp_cache(); } return true; }"),
    ("WPBakery", "if (defined('WPB_VC_VERSION')) { if (function_exists('vc_manager') && method_exists(vc_manager(), 'vc') && method_exists(vc_manager()->vc(), 'rebuild')) { vc_manager()->vc()->rebuild(); } return true; }"),
    ("Beaver Builder", "if (class_exists('FLBuilderModel')) { FLBuilderModel::delete_asset_cache_for_all_posts(); return true; }"),
    ("Avada / Fusion Builder", "if (function_exists('fusion_reset_all_caches')) { fusion_reset_all_caches(); return true; }"),
    ("Oxygen", "if (function_exists('oxygen_vsb_cache_universal_css')) { oxygen_vsb_cache_universal_css(); return true; }"),
    ("Bricks", "if (class_exists('\\\\Bricks\\\\Assets') && method_exists('\\\\Bricks\\\\Assets', 'clear_css_cache')) { \\Bricks\\Assets::clear_css_cache(); return true; } if (defined('BRICKS_VERSION')) { return true; }"),
    ("Spectra / UAG", "if (class_exists('UAGB_Helper') && method_exists('UAGB_Helper', 'delete_uag_asset_dir')) { UAGB_Helper::delete_uag_asset_dir(); return true; }"),
    # Caching and optimisation plugins.
    ("WP Rocket", "if (function_exists('rocket_clean_domain')) { rocket_clean_domain(); if (function_exists('rocket_clean_minify')) { rocket_clean_minify(); } if (function_exists('rocket_clean_cache_busting')) { rocket_clean_cache_busting(); } return true; }"),
    ("W3 Total Cache", "if (function_exists('w3tc_flush_all')) { w3tc_flush_all(); return true; }"),
    ("LiteSpeed Cache", "if (defined('LSCWP_V')) { do_action('litespeed_purge_all'); return true; }"),
    ("WP Super Cache", "if (function_exists('wp_cache_clear_cache')) { wp_cache_clear_cache(); return true; }"),
    ("WP Fastest Cache", "if (class_exists('WpFastestCache')) { do_action('wpfc_clear_all_cache', true); return true; }"),
    ("SiteGround Speed Optimizer", "if (function_exists('sg_cachepress_purge_everything')) { sg_cachepress_purge_everything(); return true; } if (defined('\\\\SiteGround_Optimizer\\\\VERSION')) { do_action('siteground_optimizer_flush_cache'); return true; }"),
    ("WP-Optimize", "if (class_exists('WPO_Page_Cache') && method_exists('WPO_Page_Cache', 'instance')) { WPO_Page_Cache::instance()->purge(); if (class_exists('WP_Optimize_Minify_Cache_Functions')) { WP_Optimize_Minify_Cache_Functions::purge(); } return true; }"),
    ("Autoptimize", "if (class_exists('autoptimizeCache')) { autoptimizeCache::clearall(); return true; }"),
    ("Hummingbird", "if (class_exists('\\\\Hummingbird\\\\WP_Hummingbird')) { do_action('wphb_clear_page_cache'); return true; }"),
    ("Cache Enabler", "if (class_exists('Cache_Enabler')) { do_action('cache_enabler_clear_complete_cache'); return true; }"),
    ("Comet Cache", "if (class_exists('comet_cache')) { comet_cache::clear(); return true; }"),
    ("Breeze", "if (class_exists('Breeze_PurgeCache')) { do_action('breeze_clear_all_cache'); return true; }"),
    ("Swift Performance", "if (class_exists('Swift_Performance_Cache')) { Swift_Performance_Cache::clear_all_cache(); return true; }"),
    ("Perfmatters", "if (defined('PERFMATTERS_VERSION')) { if (class_exists('\\\\Perfmatters\\\\CSS') && method_exists('\\\\Perfmatters\\\\CSS', 'clear_used_css')) { \\Perfmatters\\CSS::clear_used_css(); } return true; }"),
    ("FlyingPress", "if (class_exists('\\\\FlyingPress\\\\Purge') && method_exists('\\\\FlyingPress\\\\Purge', 'purge_everything')) { \\FlyingPress\\Purge::purge_everything(); return true; }"),
    ("Nginx Helper", "if (class_exists('Nginx_Helper')) { do_action('rt_nginx_helper_purge_all'); return true; }"),
    ("Powered Cache", "if (function_exists('powered_cache_flush')) { powered_cache_flush(); return true; }"),
)


def script() -> str:
    """The PHP run with ``wp eval-file`` on the copy. Prints one JSON object."""
    parts = [
        "<?php",
        "$wpm_cleared = array(); $wpm_failed = array();",
        "$wpm_try = function ($name, $code) use (&$wpm_cleared, &$wpm_failed) {",
        "    try { if ($code()) { $wpm_cleared[] = $name; } }",
        "    catch (\\Throwable $e) { $wpm_failed[] = $name . ': ' . $e->getMessage(); }",
        "};",
    ]
    for name, code in CLEARERS:
        parts.append(f"$wpm_try({json.dumps(name)}, function () {{ {code} return false; }});")
    parts += [
        "if (function_exists('wp_cache_flush')) { wp_cache_flush(); }",
        "global $wpdb;",
        "$wpdb->query(\"DELETE FROM {$wpdb->options} WHERE option_name LIKE '\\\\_transient\\\\_%' OR option_name LIKE '\\\\_site\\\\_transient\\\\_%'\");",
        "echo json_encode(array('cleared' => $wpm_cleared, 'failed' => $wpm_failed));",
    ]
    return "\n".join(parts) + "\n"


def parse(output: str) -> tuple[list[str], list[str]]:
    """(cleared, failed) from the script's output (the last JSON line)."""
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            return [str(x) for x in data.get("cleared") or []], [str(x) for x in data.get("failed") or []]
    return [], []
