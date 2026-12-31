import siteMetrics from "../data/metrics.json";
import StatValue from "../components/StatValue";
import SiteHeader, { type SiteHeaderLink } from "../components/SiteHeader";
import HeroStage from "../components/home/HeroStage";
import Film from "../components/home/Film";
import Splash from "../components/Splash";

const HOME_LINKS: SiteHeaderLink[] = [
  { href: "#capabilities", label: "What she does" },
  { href: "#day", label: "A day" },
  { href: "#memory", label: "Memory" },
  { href: "/download", label: "Download", className: "nav-cta" },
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
  {
    icon: "M16 4.5a4 4 0 0 1 4 4v7a4 4 0 0 1-8 0v-7a4 4 0 0 1 4-4ZM7.5 14.5a8.5 8.5 0 0 0 17 0M16 23v5M11.5 28h9",
    title: "Talk to her",
    sub: "Say “aanya”, then just ask.",
    points: ["The notch shows when she listens, thinks and talks", "Cut in any time, she stops and listens"],
  },
  {
    icon: "M6 6l7 18 2.6-7.4L23 14 6 6ZM18 19l6 6",
    title: "Point and ask",
    sub: "“What's this?” about anything on screen.",
    points: ["She sees where your pointer went", "Answers about that exact spot"],
  },
  {
    icon: "M16 9.5a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 0-13ZM16 13.5a2.5 2.5 0 1 1 0 5 2.5 2.5 0 0 1 0-5ZM16 4.5v2M16 25.5v2M27.5 16h-2M6.5 16h-2",
    title: "Teach her once",
    sub: "Show her a task. She does it after.",
    points: ["Record yourself doing it, talking as you go", "Next time she goes straight there"],
  },
  {
    icon: "M16 4.5c-4.4 0-7.5 3.2-7.5 7.5v5L6 21.5h20L23.5 17v-5c0-4.3-3.1-7.5-7.5-7.5ZM13 25a3 3 0 0 0 6 0",
    title: "Monitors",
    sub: "Tell her what to watch for.",
    points: ["A reply, a price drop, a full disk", "You hear the moment it happens"],
  },
  {
    icon: "M5 5h9v9H5ZM18 5h9v9h-9ZM5 18h9v9H5ZM22.5 18v9M18 22.5h9",
    title: "Your apps",
    sub: "Over a thousand, one click each.",
    points: ["Gmail, Slack, Notion, GitHub and more", "Work and personal accounts, side by side"],
  },
  {
    icon: "M6.5 7h19a2.5 2.5 0 0 1 2.5 2.5v13A2.5 2.5 0 0 1 25.5 25h-19A2.5 2.5 0 0 1 4 22.5v-13A2.5 2.5 0 0 1 6.5 7ZM4.5 9.5 16 18l11.5-8.5",
    title: "Inbox and calendar",
    sub: "Every account, one assistant.",
    points: ["Replies in your voice", "Books, moves and defends your time"],
  },
  {
    icon: "M16 4.5A11.5 11.5 0 1 0 16 27.5 11.5 11.5 0 0 0 16 4.5ZM4.5 16h23M16 4.5c3.5 3.5 3.5 19.5 0 23M16 4.5c-3.5 3.5-3.5 19.5 0 23",
    title: "The real web",
    sub: "Done, not described.",
    points: ["Fills long forms, books the table", "Works in the background, your screen stays yours"],
  },
  {
    icon: "M16 5.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7ZM8 19.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7ZM24 19.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7ZM14 12 9.8 19.8M18 12l4.2 7.8M11.5 23h9",
    title: "Other agents",
    sub: "She delegates, then checks the work.",
    points: ["Hands code to coding agents", "Tests, ships, one clean commit"],
  },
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
      <Splash />
      <SiteHeader brandHref="#top" navLabel="Sections" links={HOME_LINKS} />

      <main id="main">
        {/* ============ HERO ============ */}
        <section id="top" className="hero">
          <div className="wrap hero-grid">
            <div className="hero-copy">
              <p className="eyebrow">A personal AI assistant, on your computer</p>
              <h1>The assistant that actually runs things.</h1>
              <p className="lede">
                Talk to her. Point at things. Show her once. She does the work in your apps, and remembers.
              </p>
              <div className="cta-row">
                <a className="btn btn-primary" href="/download">
                  Download aanya
                  <Arrow />
                </a>
                <a className="btn btn-ghost" href="/signup">
                  Create an account
                </a>
              </div>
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

        {/* ============ CAPABILITIES ============ */}
        <Film />

        <section id="capabilities" className="section">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">What she does</p>
              <h2>Most of your work. Done, not drafted.</h2>
            </div>
            <div className="cap-grid">
              {CAPS.map((c) => (
                <article key={c.title} className="cap reveal">
                  <Icon d={c.icon} />
                  <h3>{c.title}</h3>
                  <p className="cap-sub">{c.sub}</p>
                  <ul>
                    {c.points.map((p) => (
                      <li key={p}>{p}</li>
                    ))}
                  </ul>
                </article>
              ))}
            </div>
          </div>
        </section>

        {/* ============ A DAY ============ */}
        <section id="day" className="section section-alt">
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
        <section id="memory" className="section">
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
              <p className="eyebrow">Where she works</p>
              <h2>One aanya. Every surface, every account.</h2>
            </div>
            <ul className="surface-grid">
              <li className="surface reveal">
                <svg
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <rect
                    x="12"
                    y="4"
                    width="8"
                    height="15"
                    rx="4"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="M7.5 14.5a8.5 8.5 0 0 0 17 0M16 23v5M11.5 28h9"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
                <h3>Voice and the notch</h3>
                <p>Say it out loud. The notch shows what she&apos;s doing.</p>
              </li>
              <li className="surface reveal">
                <svg
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <rect
                    x="4"
                    y="5"
                    width="24"
                    height="22"
                    rx="2.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    opacity=".45"
                  />
                  <rect
                    x="15"
                    y="15"
                    width="10"
                    height="8"
                    rx="2"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                </svg>
                <h3>Desktop app</h3>
                <p>Chats, tasks, monitors and your apps, in one window.</p>
              </li>
              <li className="surface reveal">
                <svg
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <rect
                    x="4"
                    y="6"
                    width="24"
                    height="20"
                    rx="2.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="M4 11h24M8.5 8.5h.01M11.5 8.5h.01"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
                <h3>Web</h3>
                <p>The full picture, from any browser.</p>
              </li>
              <li className="surface reveal">
                <svg
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <rect
                    x="4"
                    y="6"
                    width="24"
                    height="20"
                    rx="2.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="m9 12 4 4-4 4M15 20h8"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
                <h3>Terminal</h3>
                <p>For when your hands are already on the keys.</p>
              </li>
            </ul>

            <div className="services reveal">
              <h3 className="services-title">Plugs into</h3>
              <ul className="services-list">
                {["Gmail", "Google Calendar", "Outlook", "Slack", "Notion", "GitHub", "Linear", "HubSpot", "WhatsApp", "Microsoft Teams", "X", "AWS", "Your files", "Your browser", "Your terminal"].map((s) => (
                  <li key={s}>{s}</li>
                ))}
                <li className="services-more">and 1,000+ more</li>
              </ul>
            </div>
          </div>
        </section>

        {/* ============ GET HER ============ */}
        <section className="closing" id="get-aanya">
          <div className="wrap closing-inner reveal">
            <p className="closing-line">Most AI is a nice voice in a box.</p>
            <h2>Get her on your computer.</h2>
            <p className="closing-sub">Free to start. Pick your computer, create an account, and you&apos;re in.</p>
            <div className="os-picks" role="group" aria-label="Download aanya for">
              <a className="os-pick" href="/download?os=mac">Mac</a>
              <a className="os-pick" href="/download?os=windows">Windows</a>
              <a className="os-pick" href="/download?os=linux">Linux</a>
            </div>
            <div className="cta-row">
              <a className="btn btn-primary" href="/download">
                Download aanya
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
            <li><a href="/download">Download</a></li>
            <li><a href="/login">Sign in</a></li>
            <li><a href="/privacy-policy/">Privacy</a></li>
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
