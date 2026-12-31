/**
 * Pre-launch switch. While true the site is waitlist-only: /download and
 * /signup send people to /waitlist, nothing links to them or to /login, and
 * the header shows no "Sign in". /login still works by direct URL so admins
 * can reach /admin. Flip to false at release.
 */
export const PRELAUNCH = false;
