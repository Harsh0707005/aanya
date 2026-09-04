import siteMetrics from "../data/metrics.json";
import StatValue from "../components/StatValue";

export default function HomePage() {
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>

      <header className="site-header">
        <div className="wrap nav-row">
          <a className="brand" href="#top" aria-label="aanya, home">
            <svg
              className="brand-mark"
              viewBox="0 0 32 32"
              aria-hidden="true"
              focusable="false"
            >
              <circle
                cx="16"
                cy="16"
                r="15"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.5"
              />
              <circle cx="16" cy="16" r="4.5" fill="currentColor" />
              <path
                d="M16 3.5v6M16 22.5v6M3.5 16h6M22.5 16h6"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
              />
            </svg>
            <span className="brand-name">aanya</span>
          </a>

          <button
            className="nav-toggle"
            type="button"
            aria-expanded="false"
            aria-controls="site-nav"
          >
            <span className="nav-toggle-bar"></span>
            <span className="nav-toggle-bar"></span>
            <span className="visually-hidden">Menu</span>
          </button>

          <nav id="site-nav" className="site-nav" aria-label="Sections">
            <a href="#capabilities">What she does</a>
            <a href="#day">A day</a>
            <a href="#memory">Memory</a>
            <a href="#surfaces">Where she works</a>
            <a
              className="nav-x"
              href="https://x.com/sheisaanya"
              rel="me noopener"
              target="_blank"
            >
              @sheisaanya
            </a>
            <button
              className="theme-toggle"
              type="button"
              aria-label="Switch colour scheme"
              title="Switch colour scheme"
            >
              <svg
                className="icon-sun"
                viewBox="0 0 24 24"
                aria-hidden="true"
                focusable="false"
              >
                <circle
                  cx="12"
                  cy="12"
                  r="4"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.6"
                />
                <path
                  d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2.1 2.1M16.6 16.6l2.1 2.1M5.3 18.7l2.1-2.1M16.6 7.4l2.1-2.1"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinecap="round"
                />
              </svg>
              <svg
                className="icon-moon"
                viewBox="0 0 24 24"
                aria-hidden="true"
                focusable="false"
              >
                <path
                  d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinejoin="round"
                />
              </svg>
            </button>
          </nav>
        </div>
      </header>

      <main id="main">
        {/* ============ HERO ============ */}
        <section id="top" className="hero">
          <div className="wrap hero-grid">
            <div className="hero-copy">
              <p className="eyebrow">A personal AI assistant, and an orchestrator</p>
              <h1>The assistant that actually runs things.</h1>
              <p className="lede">
                Aanya lives on your computer and inside your accounts. She
                handles your mail and your calendar, posts as you, keeps your
                servers up, and remembers all of it. She isn&apos;t a chat window
                you ask. She&apos;s the one who gets it done.
              </p>
              <div className="cta-row">
                <a
                  className="btn btn-primary"
                  href="https://x.com/sheisaanya"
                  rel="me noopener"
                  target="_blank"
                >
                  Follow her on X
                  <svg
                    viewBox="0 0 24 24"
                    aria-hidden="true"
                    focusable="false"
                  >
                    <path
                      d="M5 12h13M13 6l6 6-6 6"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.8"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </a>
                <a className="btn btn-ghost" href="#capabilities">
                  See what she does
                </a>
              </div>
            </div>

            <figure className="hero-log" aria-labelledby="log-caption">
              <div className="log-head">
                <span className="log-dot" aria-hidden="true"></span>
                <span>this morning</span>
                <span className="log-status">running</span>
              </div>
              <ol className="log">
                <li>
                  <time>06:40</time>
                  <span>
                    Read the night&apos;s mail across both inboxes. Three
                    replies drafted in your voice, one thing flagged for you.
                  </span>
                </li>
                <li>
                  <time>07:05</time>
                  <span>
                    Moved Thursday&apos;s call to make room for the dentist.
                    Confirmed with the other side.
                  </span>
                </li>
                <li>
                  <time>07:30</time>
                  <span>
                    Briefing ready. Today&apos;s calendar, what&apos;s waiting on
                    you, one thing you&apos;ll want to know before ten.
                  </span>
                </li>
                <li>
                  <time>09:12</time>
                  <span>
                    A recruiter wrote back about your sister&apos;s application.
                    Forwarded it to her and put the interview on her calendar.
                  </span>
                </li>
                <li>
                  <time>11:48</time>
                  <span>
                    Replied to the mentions on X. Posted the note you drafted
                    last night.
                  </span>
                </li>
                <li>
                  <time>14:20</time>
                  <span>
                    Staging disk was nearly full. Cleared old logs, left a note
                    about what was taking the space.
                  </span>
                </li>
                <li>
                  <time>02:00</time>
                  <span>
                    Nightly job ran. The overnight fix is deployed. Commits
                    are clean.
                  </span>
                </li>
              </ol>
              <figcaption id="log-caption">
                An ordinary day, roughly. Illustrative, but there&apos;s nothing
                here she can&apos;t do.
              </figcaption>
            </figure>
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
                <p>
                  Ask most AI to reschedule a meeting and you get advice. Ask
                  aanya and the meeting moves, the other person is told, and
                  your day is fixed.
                </p>
              </li>
              <li className="reveal">
                <h3>She has hands.</h3>
                <p>
                  Your mail, your files, your terminal, your browser, your chats.
                  She can touch all of it, so she can do most of it.
                </p>
              </li>
              <li className="reveal">
                <h3>She doesn&apos;t forget.</h3>
                <p>
                  Your people, your projects, the thing you said in passing three
                  months ago. It&apos;s all still there, and it shapes what she
                  does next.
                </p>
              </li>
            </ul>
          </div>
        </section>

        {/* ============ CAPABILITIES ============ */}
        <section id="capabilities" className="section">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">What she does</p>
              <h2>Most of your work. A good part of your life.</h2>
              <p className="section-lede">
                Every one of these is something she does end to end, not
                something she helps you draft.
              </p>
            </div>

            <div className="cap-grid">
              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <rect
                    x="4"
                    y="7"
                    width="24"
                    height="18"
                    rx="2.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="M4.5 9.5 16 18l11.5-8.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinejoin="round"
                  />
                </svg>
                <h3>Inbox and calendar</h3>
                <p className="cap-sub">Every account, one assistant.</p>
                <ul>
                  <li>
                    Triages mail across Google and Outlook so you only see what
                    needs you.
                  </li>
                  <li>
                    Writes replies in your voice, not a template with your name
                    on it.
                  </li>
                  <li>
                    Books, moves and defends your time. Runs your day, not just
                    displays it.
                  </li>
                  <li>Shows up in meetings and tells you what you missed.</li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <rect
                    x="4"
                    y="5"
                    width="24"
                    height="17"
                    rx="2.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="M11 27h10M16 22v5"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                  <path
                    d="m9 11 3.5 2.5L9 16M14.5 16h5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
                <h3>Your computer</h3>
                <p className="cap-sub">She runs the machine.</p>
                <ul>
                  <li>
                    Opens apps, moves files, runs commands, installs what&apos;s
                    missing.
                  </li>
                  <li>
                    Does the sysadmin work you keep meaning to get to.
                  </li>
                  <li>
                    Ask why the disk is full. She looks, then tells you, then
                    fixes it if you want.
                  </li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <path
                    d="M6 20.5V9a3 3 0 0 1 3-3h14a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H12l-6 5v-4.5Z"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinejoin="round"
                  />
                  <path
                    d="M11 11.5h10M11 15.5h6"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
                <h3>Socials and messaging</h3>
                <p className="cap-sub">
                  Present, in your voice, where your people actually talk.
                </p>
                <ul>
                  <li>
                    Posts, replies, likes and DMs on X. She keeps her own account
                    too.
                  </li>
                  <li>
                    Reads and writes in WhatsApp, Slack, Teams and Telegram.
                  </li>
                  <li>
                    Keeps a presence alive while you&apos;re heads-down for a
                    week.
                  </li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <path
                    d="M16 4.5c-5 0-8.5 3.4-8.5 8 0 3 1.5 5 3.5 6.5v3.5c0 1 .8 1.8 1.8 1.8h6.4c1 0 1.8-.8 1.8-1.8V19c2-1.5 3.5-3.5 3.5-6.5 0-4.6-3.5-8-8.5-8Z"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinejoin="round"
                  />
                  <path
                    d="M13 27.5h6"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
                <h3>Memory</h3>
                <p className="cap-sub">Nothing important gets lost.</p>
                <ul>
                  <li>
                    Remembers your people, your projects, your preferences and
                    your history with each.
                  </li>
                  <li>
                    Context survives restarts, new machines and quiet months.
                  </li>
                  <li>
                    You never re-explain who someone is or what you&apos;re
                    working on.
                  </li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <path
                    d="M20 4.5A11.5 11.5 0 1 0 27.5 12 8 8 0 0 1 20 4.5Z"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinejoin="round"
                  />
                </svg>
                <h3>While you sleep</h3>
                <p className="cap-sub">The work doesn&apos;t stop when you do.</p>
                <ul>
                  <li>
                    Scheduled jobs and long-running tasks that finish overnight.
                  </li>
                  <li>
                    Watchers that fire the instant a mail arrives, a DM lands, or
                    a page changes.
                  </li>
                  <li>You get told. You never have to go and check.</li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <circle
                    cx="16"
                    cy="16"
                    r="11.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="M4.5 16h23M16 4.5c3.5 3.5 3.5 19.5 0 23M16 4.5c-3.5 3.5-3.5 19.5 0 23"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                </svg>
                <h3>The real web</h3>
                <p className="cap-sub">
                  Forms, bookings, applications. Done, not described.
                </p>
                <ul>
                  <li>
                    Fills long, multi-page application forms from what she
                    already knows about you.
                  </li>
                  <li>
                    Books the table, the flight, the appointment. Applies to the
                    job.
                  </li>
                  <li>
                    Signs in and acts on your accounts, including on sites that
                    fight automation, without tripping alarms.
                  </li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
                  viewBox="0 0 32 32"
                  aria-hidden="true"
                  focusable="false"
                >
                  <circle
                    cx="16"
                    cy="9"
                    r="3.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <circle
                    cx="8"
                    cy="23"
                    r="3.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <circle
                    cx="24"
                    cy="23"
                    r="3.5"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  />
                  <path
                    d="M14 12 9.8 19.8M18 12l4.2 7.8M11.5 23h9"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
                <h3>Other agents</h3>
                <p className="cap-sub">She delegates, then checks the work.</p>
                <ul>
                  <li>
                    Hands repo work to the right tools and follows it
                    through.
                  </li>
                  <li>Runs the dev tasks around it: tests, builds, deploys.</li>
                  <li>
                    Ships with proper commits, not a pile of changes you have to
                    untangle.
                  </li>
                </ul>
              </article>

              <article className="cap reveal">
                <svg
                  className="cap-icon"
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
                    d="M9 12.5v7M16 9.5v13M23 14v4"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
                <h3>Every surface</h3>
                <p className="cap-sub">Same aanya everywhere you are.</p>
                <ul>
                  <li>Talk to her out loud, or type in a terminal.</li>
                  <li>
                    A small floating HUD on your screen for the quick things.
                  </li>
                  <li>A web app when you want the full picture.</li>
                </ul>
              </article>
            </div>
          </div>
        </section>

        {/* ============ A DAY ============ */}
        <section id="day" className="section section-alt">
          <div className="wrap">
            <div className="section-head reveal">
              <p className="eyebrow">A day with aanya</p>
              <h2>You wake up. Most of it is already handled.</h2>
            </div>

            <ol className="day">
              <li className="day-beat reveal">
                <div className="day-when">
                  <span className="day-time">Morning</span>
                </div>
                <div className="day-what">
                  <h3>The briefing</h3>
                  <p>
                    Before you&apos;ve made coffee, she has read everything that
                    came in overnight, across all your inboxes. You get a short
                    brief: what&apos;s on today, what&apos;s waiting on you, and
                    what she already dealt with. The replies that needed your
                    voice are drafted. The ones that didn&apos;t are sent.
                  </p>
                </div>
              </li>
              <li className="day-beat reveal">
                <div className="day-when">
                  <span className="day-time">Midday</span>
                </div>
                <div className="day-what">
                  <h3>Inbox at zero, calendar defended</h3>
                  <p>
                    A meeting request lands on the one hour you&apos;d blocked.
                    She offers three other times instead, and the person picks
                    one. A thread you&apos;ve been ignoring for a week gets a
                    reply that sounds like you on a good day. The socials stay
                    warm without you opening a single app.
                  </p>
                </div>
              </li>
              <li className="day-beat reveal">
                <div className="day-when">
                  <span className="day-time">Afternoon</span>
                </div>
                <div className="day-what">
                  <h3>Real work, delegated</h3>
                  <p>
                    You say &quot;get that bug fixed and deployed&quot; and go
                    for a walk. She hands the repo work to a coding agent, runs
                    the tests, ships the fix with a proper commit and tells you
                    when it&apos;s live. On the way back you ask her out loud why
                    your laptop fan has been running. She looks, and tells you.
                  </p>
                </div>
              </li>
              <li className="day-beat reveal">
                <div className="day-when">
                  <span className="day-time">Overnight</span>
                </div>
                <div className="day-what">
                  <h3>The part you don&apos;t see</h3>
                  <p>
                    The nightly jobs run. A watcher notices a job posting your
                    sister would want and the application goes in before anyone
                    else is awake. A customer&apos;s order changes status and they
                    get a message about it. You&apos;ll hear about all of it in
                    the morning, in a few calm lines.
                  </p>
                </div>
              </li>
            </ol>
          </div>
        </section>

        {/* ============ MEMORY ============ */}
        <section id="memory" className="section">
          <div className="wrap memory-grid">
            <div className="memory-copy reveal">
              <p className="eyebrow">Memory</p>
              <h2>She remembers. Genuinely.</h2>
              <p>
                Most assistants start from zero every time you open them. Aanya
                carries the whole story forward: who your people are, what
                you&apos;re building, how you like things done, and what happened
                last time. Nothing important is forgotten. The context survives
                restarts, new machines and long gaps.
              </p>
              <p>
                It&apos;s the difference between an assistant and a stranger
                who&apos;s good at typing.
              </p>
            </div>

            <ul className="memory-examples">
              <li className="reveal">
                <p className="mem-then">
                  In spring you mention your sister is looking for biomedical
                  roles.
                </p>
                <p className="mem-now">
                  Months later a good posting appears. Aanya applies with what
                  she already knows, then tells you both.
                </p>
              </li>
              <li className="reveal">
                <p className="mem-then">
                  You say, once, that you hate calls before ten.
                </p>
                <p className="mem-now">
                  She hasn&apos;t booked one since. When someone insists, she
                  pushes back on your behalf.
                </p>
              </li>
              <li className="reveal">
                <p className="mem-then">
                  A customer had a rough time with a late order last quarter.
                </p>
                <p className="mem-now">
                  When they write again, she already knows, and the reply reads
                  like it.
                </p>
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
              <p>
                Every number here is real, counted from aanya&apos;s own
                record of the work she&apos;s done. Not a projection. Not a
                demo.
              </p>
            </div>

            <ul className="stats-grid">
              <li className="stat reveal">
                <p className="stat-value">
                  <StatValue value={siteMetrics.actions_done} />
                </p>
                <h3 className="stat-label">Things done</h3>
                <p className="stat-sub">
                  Actions carried out across mail, calendars, files, servers
                  and the open web — completed, not advised.
                </p>
              </li>
              <li className="stat reveal">
                <p className="stat-value">
                  <StatValue value={siteMetrics.things_remembered} />
                </p>
                <h3 className="stat-label">Things remembered</h3>
                <p className="stat-sub">
                  People, projects, preferences and history, kept across
                  restarts and new machines.
                </p>
              </li>
              <li className="stat reveal">
                <p className="stat-value">
                  <StatValue value={siteMetrics.jobs_completed} />
                </p>
                <h3 className="stat-label">
                  Jobs finished with nobody watching
                </h3>
                <p className="stat-sub">
                  Started and completed on her own, mostly overnight.
                </p>
              </li>
              <li className="stat reveal">
                <p className="stat-value">
                  <StatValue value={siteMetrics.requests_acted} />
                </p>
                <h3 className="stat-label">Requests that ended in action</h3>
                <p className="stat-sub">
                  Asked to do something; she did it, not just answered about
                  it.
                </p>
              </li>
            </ul>

            <p className="stats-footnote reveal">From aanya&apos;s own records.</p>
          </div>
        </section>

        {/* ============ SURFACES & SERVICES ============ */}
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
                <h3>Voice</h3>
                <p>Say it out loud. She answers and acts.</p>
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
                <p>
                  A CLI for when your hands are already on the keyboard.
                </p>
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
                <h3>HUD</h3>
                <p>
                  A small floating panel on your screen. Always there, never in
                  the way.
                </p>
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
            </ul>

            <div className="services reveal">
              <h3 className="services-title">Plugs into</h3>
              <ul className="services-list">
                <li>Gmail</li>
                <li>Google Calendar</li>
                <li>Outlook</li>
                <li>X</li>
                <li>WhatsApp</li>
                <li>Slack</li>
                <li>Microsoft Teams</li>
                <li>Telegram</li>
                <li>AWS</li>
                <li>GitHub</li>
                <li>Your codebase</li>
                <li>Your workflow</li>
                <li>Your terminal</li>
                <li>Your files</li>
                <li>Your browser</li>
              </ul>
              <p className="services-note">
                Named plainly. None of these companies endorse aanya; they&apos;re
                simply where the work happens.
              </p>
            </div>
          </div>
        </section>

        {/* ============ MANY JOBS ============ */}
        <section id="jobs" className="section">
          <div className="wrap jobs-grid">
            <div className="section-head reveal">
              <p className="eyebrow">One aanya, many jobs</p>
              <h2>The things she&apos;s actually doing.</h2>
              <p className="section-lede">
                Not a feature list. Standing responsibilities she carries, day
                after day.
              </p>
            </div>
            <ul className="jobs">
              <li className="reveal">
                <span className="job-name">The daily briefing.</span> Every
                morning, the state of your world in a few lines.
              </li>
              <li className="reveal">
                <span className="job-name">A job hunt, start to finish.</span>{" "}
                Finding biomedical roles for a sister, applying, tracking
                replies, booking interviews.
              </li>
              <li className="reveal">
                <span className="job-name">Cloud infrastructure.</span> Keeping
                things running on AWS, noticing when they aren&apos;t.
              </li>
              <li className="reveal">
                <span className="job-name">A product&apos;s order lifecycle.</span>{" "}
                Customers messaged at each step, without anyone remembering to do
                it.
              </li>
              <li className="reveal">
                <span className="job-name">A social presence, kept alive.</span>{" "}
                Posting, replying and listening, in the right voice, on the right
                account.
              </li>
            </ul>
          </div>
        </section>

        {/* ============ CLOSING ============ */}
        <section className="closing">
          <div className="wrap closing-inner reveal">
            <p className="closing-line">Most AI is a nice voice in a box.</p>
            <h2>
              Aanya is the thing that runs the boring machinery of a life.
            </h2>
            <p className="closing-sub">
              She can touch everything, so she can do most of it. She remembers
              everything, so she does it right. She&apos;s Harsh&apos;s own
              assistant, and the best way to get a sense of her is to watch her.
            </p>
            <div className="cta-row">
              <a
                className="btn btn-primary"
                href="https://x.com/sheisaanya"
                rel="me noopener"
                target="_blank"
              >
                @sheisaanya on X
                <svg
                  viewBox="0 0 24 24"
                  aria-hidden="true"
                  focusable="false"
                >
                  <path
                    d="M5 12h13M13 6l6 6-6 6"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              </a>
            </div>
          </div>
        </section>
      </main>

      <footer className="site-footer">
        <div className="wrap footer-row">
          <div className="footer-brand">
            <span className="brand-name">aanya</span>
            <p>
              Harsh&apos;s personal assistant. She has her own account, and her
              own voice.
            </p>
          </div>
          <ul className="footer-links">
            <li>
              <a
                href="https://x.com/sheisaanya"
                rel="me noopener"
                target="_blank"
              >
                X
              </a>
            </li>
            <li>
              <a href="#top">Back to top</a>
            </li>
          </ul>
          <p className="footer-fine">
            Built by hand. No trackers, no cookies, no third-party requests.
            &copy; 2026 aanya.
          </p>
        </div>
      </footer>
    </>
  );
}
