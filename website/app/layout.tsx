import type { Metadata, Viewport } from "next";
import "./globals.css";
import SiteEnhancements from "@/components/SiteEnhancements";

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

export const viewport: Viewport = {
  colorScheme: "dark light",
  themeColor: [
    { media: "(prefers-color-scheme: dark)", color: "#0e0d0b" },
    { media: "(prefers-color-scheme: light)", color: "#f5f2ea" },
  ],
};

/* Pre-paint theme script — same behaviour as the old js/theme.js */
const themeInitScript = `(function () {
  var html = document.documentElement;
  html.classList.add('js');
  try {
    var saved = localStorage.getItem('aanya-theme');
    if (saved === 'light' || saved === 'dark') html.setAttribute('data-theme', saved);
  } catch (e) { /* storage unavailable; fall back to OS preference */ }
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
      </head>
      <body>
        {children}
        <SiteEnhancements />
      </body>
    </html>
  );
}
