<?php
/**
 * Test fixture only (must-use plugin on the disposable source sites).
 * Stands in for a CAPTCHA or two-step login plugin. Switched by the file
 * wp-content/login-guard: "captcha" or "2fa". Without the file it does nothing.
 *   captcha: the login form shows a reCAPTCHA box and every form login is refused.
 *   2fa:     a correct password leads to a code screen; no code is ever accepted.
 * A session made elsewhere (as by a person in their browser) works as usual.
 */
$wpm_guard_file = WP_CONTENT_DIR . '/login-guard';
$wpm_guard = is_readable($wpm_guard_file) ? trim(file_get_contents($wpm_guard_file)) : '';
if ($wpm_guard === 'captcha') {
    add_action('login_form', function () {
        echo '<script src="https://www.google.com/recaptcha/api.js"></script><div class="g-recaptcha" data-sitekey="test"></div>';
    });
    add_filter('authenticate', function ($user, $username) {
        if ($username !== '' && $username !== null && empty($_POST['g-recaptcha-response'])) {
            return new WP_Error('captcha', '<strong>Error:</strong> Please solve the CAPTCHA.');
        }
        return $user;
    }, 99, 2);
}
if ($wpm_guard === '2fa') {
    add_filter('authenticate', function ($user) {
        if ($user instanceof WP_User && isset($_POST['pwd'])) {
            login_header('Two-step login');
            echo '<form name="validate_2fa_form" method="post"><p>Enter the authentication code from your app.</p>'
                . '<input type="text" name="authcode" id="authcode" autocomplete="one-time-code"><input type="submit" value="Verify"></form>';
            login_footer();
            exit;
        }
        return $user;
    }, 99);
}
