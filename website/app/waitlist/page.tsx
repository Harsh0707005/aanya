import type { Metadata } from "next";
import SiteHeader from "@/components/SiteHeader";
import WaitlistForm from "@/components/WaitlistForm";
import OfferBanner from "@/components/OfferBanner";

export const metadata: Metadata = {
  title: "Join the waitlist — aanya",
  description: "Get aanya early. The first 200 get a month free and 30% off for life. Tell us your name, email and what you use, and we'll reach out as soon as she's ready.",
};

export default function WaitlistPage() {
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />
      <main id="main" className="wl-page">
        <div className="wrap">
          <OfferBanner />
        </div>
        <div className="wrap wl-wrap">
          <WaitlistForm />
          <aside className="wl-side" aria-label="What you're signing up for">
            <p className="eyebrow">What you get</p>
            <ul>
              <li><b>Talk to her.</b> Say “aanya” and ask.</li>
              <li><b>Point and ask.</b> “What's this?” about anything on screen.</li>
              <li><b>Teach her once.</b> Show a task, she does it after.</li>
              <li><b>Monitors.</b> She watches, and tells you the moment.</li>
              <li><b>Your apps.</b> Over a thousand, one click each.</li>
            </ul>
          </aside>
        </div>
      </main>
    </>
  );
}
