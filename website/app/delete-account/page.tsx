import type { Metadata } from "next";
import SiteHeader from "@/components/SiteHeader";

export const metadata: Metadata = {
  title: "Delete your account · aanya",
  description:
    "How to delete your aanya account and the data that belongs to it, from the phone app, the desktop app or the web.",
  alternates: { canonical: "/delete-account/" },
};

const CONTACT = "hello@doitaanya.com";
const SUBJECT = "Delete my aanya account";

export default function DeleteAccountPage() {
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="legal-page">
        <article className="wrap legal">
          <header className="legal-head">
            <p className="legal-kicker">Your account</p>
            <h1>Delete your aanya account</h1>
            <p className="legal-meta">For the aanya apps on Android, iPhone, Mac, Windows and Linux</p>
          </header>

          <p>
            You can ask us to delete your aanya account and everything stored with it at any
            time. It does not matter which aanya app you use. The steps are the same.
          </p>

          <h2 id="how">How to ask</h2>
          <ol>
            <li>
              Write an email to{" "}
              <a href={`mailto:${CONTACT}?subject=${encodeURIComponent(SUBJECT)}`}>{CONTACT}</a>{" "}
              from the email address you use to sign in to aanya.
            </li>
            <li>
              Use the subject &ldquo;{SUBJECT}&rdquo;. You do not need to give a reason.
            </li>
            <li>
              We reply to confirm it is you, then delete the account. We act on every request
              within 30 days.
            </li>
          </ol>

          <h2 id="what">What is deleted</h2>
          <ul>
            <li>Your account: name, email address, password hash and sign-in sessions.</li>
            <li>Your conversations, the files and photos you attached, and aanya&apos;s replies.</li>
            <li>Everything in Memory, including notes, routines and saved documents.</li>
            <li>Connections to other apps. aanya loses access to them at once.</li>
            <li>Schedules and anything she was watching for you.</li>
          </ul>

          <h2 id="kept">What is kept, and for how long</h2>
          <p>
            Your data is removed from our live systems when the account is deleted. Copies in
            backups are removed within 30 days. After that we keep only what the law requires us
            to keep, such as a record that the deletion request was made.
          </p>

          <h2 id="part">Deleting only some of your data</h2>
          <p>
            You do not have to delete the whole account. In the app, open Memory to delete any
            note she keeps about you, and open connected apps to disconnect one. To delete
            specific conversations or anything else without closing your account, email{" "}
            <a href={`mailto:${CONTACT}`}>{CONTACT}</a> from your account&apos;s address and say
            what should go.
          </p>

          <p>
            More detail on what aanya stores is in the{" "}
            <a href="/privacy-policy/">privacy policy</a>.
          </p>
        </article>
      </main>

      <footer className="site-footer">
        <div className="wrap footer-row">
          <div className="footer-brand">
            <span className="brand-name">aanya</span>
          </div>
          <ul className="footer-links">
            <li><a href="/">Home</a></li>
            <li><a href="/privacy-policy/">Privacy</a></li>
          </ul>
          <p className="footer-fine">&copy; 2026 aanya.</p>
        </div>
      </footer>
    </>
  );
}
