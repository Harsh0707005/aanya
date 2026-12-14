import type { Metadata } from "next";
import SiteHeader from "@/components/SiteHeader";

export const metadata: Metadata = {
  title: "Privacy Policy · aanya",
  description:
    "What aanya collects, how she uses it, who processes it, and how to see or delete it. Includes how data from Google and other connected apps is handled.",
  alternates: { canonical: "/privacy-policy/" },
};

const UPDATED = "15 December 2026";
const CONTACT = "hello@doitaanya.com";

export default function PrivacyPolicyPage() {
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="legal-page">
        <article className="wrap legal">
          <header className="legal-head">
            <p className="legal-kicker">Privacy Policy</p>
            <h1>What aanya knows about you, and what happens to it</h1>
            <p className="legal-meta">Last updated {UPDATED}</p>
          </header>

          <p>
            aanya is a personal assistant. You talk or type to her, and she does things for you on
            your computer and in the apps you connect. To do that she has to handle your
            information. This page says what she handles, why, who else touches it, and how you
            can see it or remove it.
          </p>
          <p>
            This policy covers the aanya desktop app, the aanya phone app, the website at
            doitaanya.com, and the aanya service at api.doitaanya.com. Questions go to{" "}
            <a href={`mailto:${CONTACT}`}>{CONTACT}</a>.
          </p>

          <h2 id="collect">What we collect</h2>
          <h3>Your account</h3>
          <p>
            Your name, email address and a password. The password is stored only as a salted
            hash, so we cannot read it. We also keep sign-in sessions and the version and
            operating system of the app you use.
          </p>
          <h3>What you say and send</h3>
          <p>
            Your messages, the files and screenshots you attach, and aanya&apos;s replies. If you
            use voice, your speech is turned into text on your own computer when your system
            supports it. Otherwise the recording is sent to our server for transcription and is
            not kept after the text comes back.
          </p>
          <h3>Memory</h3>
          <p>
            aanya keeps notes so she does not have to be told things twice: facts about you and
            your work, how you like things done, places she has learned her way around, and
            routines you have taught her. You can read, correct and delete every one of them in
            the Memory screen of the app.
          </p>
          <h3>Work she does for you</h3>
          <p>
            A record of the tasks she ran and the steps she took, so you can see what happened
            and so she can pick work back up. Commands she runs on your computer run there. Their
            output comes to our server only as part of the task you asked for.
          </p>
          <h3>Connected apps</h3>
          <p>
            When you connect an app, aanya can read or act in it within the access you approved.
            She fetches data from the app when a request needs it. She does not copy your whole
            account. See the section on connected apps and Google below.
          </p>
          <p>
            She also looks in on your connected apps on her own, a few times a day, to see
            whether anything new there needs you soon, such as a message waiting on your answer
            or something due. On these visits she only reads. She does not reply, edit, accept
            or change anything. If she finds something she tells you in the &quot;From aanya&quot;
            chat and, on the phone app, with a notification. You can turn this off under Memory,
            in &quot;Looking out for&quot;.
          </p>
          <h3>Notifications on your phone</h3>
          <p>
            If you allow notifications in the phone app, we store a device token for your phone
            so aanya can reach it. Notifications are delivered through Google&apos;s Firebase
            Cloud Messaging, which receives the token and the text of the notification. The
            token is removed when you sign out. On the phone, speech you dictate is turned into
            text by your phone&apos;s own speech recognition (Apple&apos;s or Google&apos;s),
            which may process the audio on their servers depending on your phone.
          </p>
          <h3>What we do not collect</h3>
          <p>
            This website has no analytics, no advertising trackers and no third-party cookies.
            The app does not record your screen, microphone or keystrokes in the background. The
            screen is looked at only when you ask about it or start a teaching session, and
            teaching recordings are deleted after they are processed.
          </p>

          <h2 id="use">How we use it</h2>
          <ul>
            <li>To answer you and carry out what you asked.</li>
            <li>To remember what you told her, for your later requests only.</li>
            <li>To keep the service running, find faults and stop abuse.</li>
            <li>To email you about your account: sign-in, access requests and service notices.</li>
          </ul>
          <p>
            We do not sell your information. We do not use it for advertising. We do not use
            your content to train AI models.
          </p>

          <h2 id="google">Connected apps and Google user data</h2>
          <p>
            Apps are connected through an authorization page run by the app itself. You approve
            the access there and you can take it back at any time. aanya never sees your
            password for a connected app.
          </p>
          <p>
            <strong>Google.</strong> If you connect a Google product such as Google Chat, aanya
            asks for the narrowest access the feature needs. For Google Chat that is read access
            to your spaces, messages and memberships, plus your email address so she can tell
            you which account is connected.
          </p>
          <ul>
            <li>
              <strong>What she reads:</strong> the names of your spaces and direct messages,
              their members, and messages in them, when you ask something that needs them (for
              example &quot;what did the design team decide yesterday?&quot;), and when she
              looks in on your connected apps to tell you about something that needs you.
            </li>
            <li>
              <strong>What she does with it:</strong> she uses it to answer that request and
              shows you the result. She may save a short note in Memory when you ask her to
              remember something or when a fact is clearly useful for later, and you can delete
              that note.
            </li>
            <li>
              <strong>What she does not do:</strong> she does not post, edit or delete anything
              in Google Chat with read access. Google user data is not sold, not used for
              advertising, not shown to other aanya users, and not used to develop, improve or
              train generalized AI or machine-learning models.
            </li>
            <li>
              <strong>Who can see it:</strong> no person at aanya reads it, unless you ask us to
              look into a problem, it is needed for security, or the law requires it.
            </li>
          </ul>
          <p>
            aanya&apos;s use and transfer of information received from Google APIs to any other
            app will adhere to the{" "}
            <a
              href="https://developers.google.com/terms/api-services-user-data-policy"
              rel="noopener"
              target="_blank"
            >
              Google API Services User Data Policy
            </a>
            , including the Limited Use requirements.
          </p>

          <h2 id="processors">Who else processes it</h2>
          <p>
            aanya relies on a small number of companies to run. They receive only what is needed
            for their part, and only to provide the service to you.
          </p>
          <ul>
            <li>
              <strong>AI model providers</strong> (Anthropic, OpenAI, DeepSeek, Google, xAI):
              the text of a request and the material needed to answer it are sent to a model to
              produce the reply.
            </li>
            <li>
              <strong>Composio</strong>: holds the connection to each app you connect and passes
              aanya&apos;s requests to that app.
            </li>
            <li>
              <strong>Amazon Web Services</strong>: hosts our server and database, in the Mumbai
              region.
            </li>
            <li>
              <strong>Resend</strong>: sends account emails.
            </li>
          </ul>
          <p>
            We may also disclose information when the law requires it, or to protect someone
            from serious harm.
          </p>

          <h2 id="keep">How long we keep it</h2>
          <p>
            Conversations, memory and task records are kept while your account exists, so that
            aanya keeps working the way you have taught her. Files you attach are kept with the
            conversation they belong to. Voice recordings sent for transcription and teaching
            recordings are deleted after processing. When you delete your account, your data is
            deleted from our live systems, and from backups within 30 days.
          </p>

          <h2 id="rights">Seeing, correcting and deleting your data</h2>
          <ul>
            <li>
              <strong>Memory:</strong> open Memory in the app to read, edit or delete anything
              she remembers.
            </li>
            <li>
              <strong>Connected apps:</strong> open Connectors and choose Disconnect. For Google
              you can also remove access at{" "}
              <a href="https://myaccount.google.com/permissions" rel="noopener" target="_blank">
                myaccount.google.com/permissions
              </a>
              . Disconnecting stops all further access at once.
            </li>
            <li>
              <strong>Everything:</strong> email <a href={`mailto:${CONTACT}`}>{CONTACT}</a>{" "}
              from your account&apos;s address to get a copy of your data or to delete your
              account and all of it. We act on these requests within 30 days. The steps are on
              the <a href="/delete-account/">delete your account</a> page.
            </li>
          </ul>

          <h2 id="security">Security</h2>
          <p>
            Connections to aanya are encrypted in transit. Credentials for connected apps are
            held by the connection provider or encrypted on our server, and are never shown to
            the AI model. Each person&apos;s data is kept separate from everyone else&apos;s. No
            system is perfectly secure. If something goes wrong that affects your data, we will
            tell you.
          </p>

          <h2 id="children">Children</h2>
          <p>aanya is not for children under 13, and we do not knowingly collect their data.</p>

          <h2 id="changes">Changes to this policy</h2>
          <p>
            If we change how your information is handled, we will update this page and the date
            at the top. For a change that matters, we will also tell you in the app or by email
            before it takes effect.
          </p>

          <h2 id="contact">Contact</h2>
          <p>
            <a href={`mailto:${CONTACT}`}>{CONTACT}</a>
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
