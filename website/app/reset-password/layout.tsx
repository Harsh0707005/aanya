import type { Metadata } from "next";

// The link in the email carries a one-time token. Keep this page out of search
// results and never let the address leak in a Referer header.
export const metadata: Metadata = {
  title: "Set your password · aanya",
  robots: { index: false, follow: false },
  referrer: "no-referrer",
};

export default function Layout({ children }: { children: React.ReactNode }) {
  return children;
}
