/**
 * Pre-launch switch. While true the site is waitlist-only: /download and
 * /signup send people to /waitlist, nothing links to them or to /login, and
 * the header shows no "Sign in". /login still works by direct URL so admins
 * can reach /admin. Flip to false at release.
 */
export const PRELAUNCH = true;

/** The founding offer, shown on the site and in the welcome email. */
export const FOUNDING = {
  limit: 200,
  short: "First 200 get 1 month free + 30% off for life",
  long: "The first 200 people on the waitlist get their first month free and 30% off for life when aanya is released.",
};
