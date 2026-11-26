import type { Metadata, Viewport } from "next";
import Script from "next/script";
import "@fontsource-variable/bricolage-grotesque/opsz.css";
import "./globals.css";
import SiteEnhancements from "@/components/SiteEnhancements";

/*
 * Baked into the static export (output: "export" has no runtime env).
 * https://www.googletagmanager.com/gtag/js?id=G-EVQD1G9QN9
 */
const GA_MEASUREMENT_ID = "G-EVQD1G9QN9";

/*
 * The single place to set the absolute site URL (OG/Twitter images, canonical
 * metadata). Committed here rather than patched on the server so deploys stay
 * clean fast-forwards.
 */
export const SITE_URL = "https://doitaanya.com";

export const metadata: Metadata = {
  metadataBase: new URL(SITE_URL),
  title: "aanya — the assistant that actually runs things",
  description:
    "Aanya is a personal AI assistant that lives on your computer and in your accounts. She runs your inbox and calendar, posts as you, keeps your servers up, does the work while you sleep, and remembers all of it.",
  openGraph: {
    type: "website",
    title: "aanya — the assistant that actually runs things",
    description:
      "Not a chatbot that answers. An assistant that runs your inbox, your calendar, your computer, your socials and your servers, and remembers everything.",
    siteName: "aanya",
    images: [
      {
        url: "/og.png",
        width: 1200,
        height: 630,
      },
    ],
  },
  twitter: {
    card: "summary_large_image",
    site: "@sheisaanya",
    title: "aanya — the assistant that actually runs things",
    description:
      "Not a chatbot that answers. An assistant that runs your inbox, your calendar, your computer, your socials and your servers, and remembers everything.",
    images: ["/og.png"],
  },
  icons: {
    icon: [
      { url: "/favicon.svg", type: "image/svg+xml" },
      { url: "/favicon-32.png", sizes: "32x32", type: "image/png" },
    ],
    apple: [{ url: "/apple-touch-icon.png" }],
  },
};

/*
 * Light is the site default, so the browser chrome defaults to the light
 * background. The OS media queries are gone on purpose: a themeColor keyed on
 * prefers-color-scheme would contradict a light default for OS-dark visitors.
 * SiteEnhancements keeps this meta in sync when the toggle is used.
 */
export const viewport: Viewport = {
  colorScheme: "light dark",
  themeColor: "#f5f6f8",
};

/* Pre-paint theme script — same behaviour as the old js/theme.js */
const themeInitScript = `(function () {
  var html = document.documentElement;
  html.classList.add('js');
  try {
    var saved = localStorage.getItem('aanya-theme');
    if (saved === 'light' || saved === 'dark') html.setAttribute('data-theme', saved);
  } catch (e) { /* storage unavailable; fall back to the light default */ }
})();`;

/* Pre-paint splash decision (homepage only): every visit, never with reduced
 * motion. components/Splash.tsx reads html.splash-on. */
const splashInitScript = `(function () {
  try {
    var p = location.pathname;
    if (p !== '/' && p !== '') return;
    if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    document.documentElement.classList.add('splash-on');
  } catch (e) {}
})();`;

/* Pre-paint auth hint — if a token is present, hide guest Log in/Sign up
 * until whoami finishes so a returning visitor never flashes the signed-out
 * header. Absence of a token marks signed-out immediately. */
const authInitScript = `(function () {
  var html = document.documentElement;
  try {
    if (localStorage.getItem('aanya-token')) html.setAttribute('data-auth', 'pending');
    else html.setAttribute('data-auth', 'out');
  } catch (e) {
    html.setAttribute('data-auth', 'out');
  }
})();`;

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script
          dangerouslySetInnerHTML={{ __html: themeInitScript }}
        />
        <script
          dangerouslySetInnerHTML={{ __html: authInitScript }}
        />
        <script
          dangerouslySetInnerHTML={{ __html: splashInitScript }}
        />
      </head>
      <body>
        {children}
        <SiteEnhancements />
        <Script
          src={`https://www.googletagmanager.com/gtag/js?id=${GA_MEASUREMENT_ID}`}
          strategy="afterInteractive"
        />
        <Script id="google-analytics" strategy="afterInteractive">
          {`
            window.dataLayer = window.dataLayer || [];
            function gtag(){dataLayer.push(arguments);}
            gtag('js', new Date());
            gtag('config', '${GA_MEASUREMENT_ID}');
          `}
        </Script>
      </body>
    </html>
  );
}
