import siteMetrics from "../data/metrics.json";
import StatValue from "../components/StatValue";
import SiteHeader, { type SiteHeaderLink } from "../components/SiteHeader";
import HeroStage from "../components/home/HeroStage";
import FeatureExplorer from "../components/home/FeatureExplorer";
import CursorAura from "../components/home/CursorAura";

const HOME_LINKS: SiteHeaderLink[] = [
  { href: "#try", label: "Try her" },
  { href: "#capabilities", label: "What she does" },
  { href: "#memory", label: "Memory" },
  { href: "/download", label: "Download" },
  { href: "/waitlist", label: "Join the waitlist", className: "nav-cta" },
];

const Arrow = () => (
  <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
    <path d="M5 12h13M13 6l6 6-6 6" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

function Icon({ d }: { d: string }) {
  return (
    <svg className="cap-icon" viewBox="0 0 32 32" aria-hidden="true" focusable="false">
      <path d={d} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

const CAPS = [
  { icon: "M6.5 7h19a2.5 2.5 0 0 1 2.5 2.5v13A2.5 2.5 0 0 1 25.5 25h-19A2.5 2.5 0 0 1 4 22.5v-13A2.5 2.5 0 0 1 6.5 7ZM4.5 9.5 16 18l11.5-8.5", title: "Inbox and calendar", line: "Triages mail, replies in your voice, defends your time." },
  { icon: "M6.5 5h19A2.5 2.5 0 0 1 28 7.5v12a2.5 2.5 0 0 1-2.5 2.5h-19A2.5 2.5 0 0 1 4 19.5v-12A2.5 2.5 0 0 1 6.5 5ZM11 27h10M16 22v5M9 11l3.5 2.5L9 16M14.5 16h5", title: "Your computer", line: "Opens apps, moves files, runs commands, fixes the full disk." },
  { icon: "M16 4.5A11.5 11.5 0 1 0 16 27.5 11.5 11.5 0 0 0 16 4.5ZM4.5 16h23M16 4.5c3.5 3.5 3.5 19.5 0 23M16 4.5c-3.5 3.5-3.5 19.5 0 23", title: "The real web", line: "Fills the long forms, books the table, applies to the job." },
  { icon: "M6 20.5V9a3 3 0 0 1 3-3h14a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H12l-6 5v-4.5ZM11 11.5h10M11 15.5h6", title: "Messages and socials", line: "WhatsApp, Slack, Teams, X. Present, in your voice." },
  { icon: "M20 4.5A11.5 11.5 0 1 0 27.5 12 8 8 0 0 1 20 4.5Z", title: "While you sleep", line: "Scheduled jobs finish overnight. You get a calm summary." },
  { icon: "M16 5.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7ZM8 19.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7ZM24 19.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7ZM14 12 9.8 19.8M18 12l4.2 7.8M11.5 23h9", title: "Other agents", line: "Hands code to coding agents, checks the work, ships it." },
];

const DAY = [
  { when: "7:30", what: "Briefing ready", note: "Overnight mail read. Replies drafted. One thing flagged." },
  { when: "11:00", what: "Calendar defended", note: "A call landed on your focus block. She offered three other times." },
  { when: "15:20", what: "Bug fixed", note: "“Get that fixed and shipped.” Tests pass, one clean commit." },
  { when: "02:00", what: "The quiet part", note: "A monitor fired, an application went in. You'll hear at breakfast." },
];

export default function HomePage() {
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <CursorAura />
      <SiteHeader brandHref="#top" navLabel="Sections" links={HOME_LINKS} />

      <main id="main">
        {/* ============ HERO ============ */}
        <section id="top" className="hero">
          <div className="wrap hero-grid">
            <div className="hero-copy">
              <p className="eyebrow">Your assistant, on your computer</p>
              <h1>The assistant that actually runs things.</h1>
              <p className="lede">
                Talk to her. Point at things. Show her once. She does the work in your apps, and remembers.
              </p>
              <div className="cta-row">
                <a className="btn btn-primary" href="/waitlist">
                  Join the waitlist
                  <Arrow />
                </a>
                <a className="btn btn-ghost" href="/download">
                  Download for macOS
                </a>
              </div>
              <p className="hero-hint">
                <span className="hero-hint-dot" aria-hidden="true" />
                Hover the screen to pause it. Or scroll down and try her yourself.
              </p>
            </div>
            <HeroStage />
          </div>
        </section>

        {/* ============ NOT A CHATBOT ============ */}
        <section className="strip" aria-labelledby="strip-title">
          <div className="wrap">
            <h2 id="strip-title" className="visually-hidden">
              What makes her different
            </h2>
            <ul className="strip-grid">
              <li className="reveal">
                <h3>A chatbot answers. She acts.</h3>
                <p>Ask to move a meeting and the meeting moves.</p>
              </li>
              <li className="reveal">
                <h3>She has hands.</h3>
                <p>Mail, files, terminal, browser, chats. All of it.</p>
              </li>
              <li className="reveal">
                <h3>She doesn&apos;t forget.</h3>
                <p>The thing you said in passing in March still counts.</p>
              </li>
            </ul>
          </div>
        </section>

        {/* ============ TRY HER ============ */}
        <section id="try" className="section try">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">Try her</p>
              <h2>Don&apos;t read about it. Poke it.</h2>
              <p className="section-lede">Six things she does now. Each one below is a little demo you can play with.</p>
            </div>
            <FeatureExplorer />
          </div>
        </section>

        {/* ============ CAPABILITIES ============ */}
        <section id="capabilities" className="section section-alt">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">What she does</p>
              <h2>Most of your work. Done, not drafted.</h2>
            </div>
            <div className="cap-grid cap-grid--tight">
              {CAPS.map((c) => (
                <article key={c.title} className="cap cap--tight reveal">
                  <Icon d={c.icon} />
                  <h3>{c.title}</h3>
                  <p>{c.line}</p>
                </article>
              ))}
            </div>
          </div>
        </section>

        {/* ============ A DAY ============ */}
        <section id="day" className="section">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">A day with aanya</p>
              <h2>You wake up. Most of it is handled.</h2>
            </div>
            <ol className="day-line">
              {DAY.map((d) => (
                <li key={d.when} className="reveal">
                  <time>{d.when}</time>
                  <b>{d.what}</b>
                  <span>{d.note}</span>
                </li>
              ))}
            </ol>
          </div>
        </section>

        {/* ============ MEMORY ============ */}
        <section id="memory" className="section section-alt">
          <div className="wrap memory-grid">
            <div className="memory-copy reveal">
              <p className="eyebrow">Memory</p>
              <h2>She remembers. Genuinely.</h2>
              <p>Your people, your projects, how you like things done. It survives restarts, new machines and quiet months.</p>
            </div>
            <ul className="memory-examples">
              <li className="reveal">
                <p className="mem-then">You mention, once, that you hate calls before ten.</p>
                <p className="mem-now">She hasn&apos;t booked one since.</p>
              </li>
              <li className="reveal">
                <p className="mem-then">In spring you&apos;re quietly thinking about a new role.</p>
                <p className="mem-now">A good posting appears in autumn. She applies, then tells you.</p>
              </li>
              <li className="reveal">
                <p className="mem-then">A customer had a rough time with a late order.</p>
                <p className="mem-now">When they write again, her reply already knows.</p>
              </li>
            </ul>
          </div>
        </section>

        {/* ============ THE RECORD ============ */}
        <section id="record" className="section record">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">The record</p>
              <h2>Receipts, not promises.</h2>
              <p>Counted from her own record of real work.</p>
            </div>
            <ul className="stats-grid">
              <li className="stat reveal">
                <p className="stat-value"><StatValue value={siteMetrics.actions_done} /></p>
                <h3 className="stat-label">Things done</h3>
              </li>
              <li className="stat reveal">
                <p className="stat-value"><StatValue value={siteMetrics.things_remembered} /></p>
                <h3 className="stat-label">Things remembered</h3>
              </li>
              <li className="stat reveal">
                <p className="stat-value"><StatValue value={siteMetrics.jobs_completed} /></p>
                <h3 className="stat-label">Jobs finished unwatched</h3>
              </li>
              <li className="stat reveal">
                <p className="stat-value"><StatValue value={siteMetrics.requests_acted} /></p>
                <h3 className="stat-label">Requests that became action</h3>
              </li>
            </ul>
          </div>
        </section>

        {/* ============ SURFACES ============ */}
        <section id="surfaces" className="section section-alt">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">Where she lives</p>
              <h2>One aanya. Wherever you are.</h2>
            </div>
            <ul className="surface-grid">
              <li className="surface reveal">
                <span className="surface-notch" aria-hidden="true" />
                <h3>The notch</h3>
                <p>Listening, thinking, talking. Glanceable, never in the way.</p>
              </li>
              <li className="surface reveal">
                <span className="surface-glyph" aria-hidden="true">⌘</span>
                <h3>Desktop app</h3>
                <p>Chats, tasks, monitors and your apps, in one window.</p>
              </li>
              <li className="surface reveal">
                <span className="surface-glyph" aria-hidden="true">◎</span>
                <h3>Web</h3>
                <p>The full picture from any browser.</p>
              </li>
              <li className="surface reveal">
                <span className="surface-glyph surface-glyph--mono" aria-hidden="true">&gt;_</span>
                <h3>Terminal</h3>
                <p>For when your hands are on the keys.</p>
              </li>
            </ul>
          </div>
        </section>

        {/* ============ WAITLIST ============ */}
        <section className="closing" id="waitlist-cta">
          <div className="wrap closing-inner reveal">
            <p className="closing-line">Most AI is a nice voice in a box.</p>
            <h2>Get her before everyone else does.</h2>
            <p className="closing-sub">We&apos;re letting people in a few at a time. Tell us what you use.</p>
            <div className="os-picks" role="group" aria-label="Join the waitlist for">
              <a className="os-pick" href="/waitlist?os=mac">Mac</a>
              <a className="os-pick" href="/waitlist?os=windows">Windows</a>
              <a className="os-pick" href="/waitlist?os=linux">Linux</a>
            </div>
            <div className="cta-row">
              <a className="btn btn-primary" href="/waitlist">
                Join the waitlist
                <Arrow />
              </a>
            </div>
          </div>
        </section>
      </main>

      <footer className="site-footer">
        <div className="wrap footer-row">
          <div className="footer-brand">
            <span className="brand-name">aanya</span>
            <p>Your personal assistant. She has her own account, and her own voice.</p>
          </div>
          <ul className="footer-links">
            <li><a href="/waitlist">Waitlist</a></li>
            <li><a href="/download">Download</a></li>
            <li>
              <a href="https://x.com/sheisaanya" rel="me noopener" target="_blank">
                @sheisaanya on X
              </a>
            </li>
            <li><a href="#top">Back to top</a></li>
          </ul>
          <p className="footer-fine">
            Built by hand. No trackers, no cookies, no third-party requests. &copy; 2026 aanya.
          </p>
        </div>
      </footer>
    </>
  );
}
