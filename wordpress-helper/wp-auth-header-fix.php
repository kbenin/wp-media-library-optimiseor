<?php
/**
 * Plugin Name: Application Password Header Fix
 * Description: Lets WordPress Application Passwords work on hosts that strip the
 *              Authorization header. Reads the login from an "X-WP-Auth" header
 *              instead. The password is still fully checked by WordPress.
 *              Safe to delete once you've finished running the image optimizer.
 */

$wp_auth_fix_is_rest = isset( $_SERVER['REQUEST_URI'] )
	&& ( false !== strpos( $_SERVER['REQUEST_URI'], '/wp-json/' )
		|| false !== strpos( $_SERVER['REQUEST_URI'], 'rest_route=' ) );

if ( $wp_auth_fix_is_rest ) {
	$status = 'loaded-no-header';

	if ( ! empty( $_SERVER['PHP_AUTH_USER'] ) ) {
		$status = 'native-auth-arrived';
	} elseif ( ! empty( $_SERVER['HTTP_X_WP_AUTH'] ) ) {
		$decoded = base64_decode( $_SERVER['HTTP_X_WP_AUTH'], true );
		if ( $decoded && strpos( $decoded, ':' ) !== false ) {
			list( $user, $pass ) = explode( ':', $decoded, 2 );
			$_SERVER['PHP_AUTH_USER'] = $user;
			$_SERVER['PHP_AUTH_PW']   = $pass;
			$status = 'applied';
		} else {
			$status = 'bad-header';
		}
	}

	// If another plugin asks "who is logged in?" very early, WordPress may not yet
	// know this is a REST request and skips Application Passwords. This fixes that.
	add_filter( 'application_password_is_api_request', '__return_true' );

	// Tell the optimizer script what happened (shown by its "diagnose" command)
	// and make sure no cache serves an old reply.
	if ( ! headers_sent() ) {
		header( 'X-WP-Auth-Fix: ' . $status );
		header( 'Cache-Control: no-cache, no-store, must-revalidate' );
	}
}
