import type { Metadata } from "next";
import { Inter, JetBrains_Mono } from "next/font/google";
import "./globals.css";

// Inter is the cross-platform fallback when Segoe UI Variable isn't available
// (i.e. anywhere that isn't Windows). Segoe UI Variable is the primary face on
// employee Windows machines and is wired in globals.css ahead of Inter.
const inter = Inter({
  variable: "--font-inter",
  subsets: ["latin"],
  display: "swap",
});

const mono = JetBrains_Mono({
  variable: "--font-mono-fallback",
  subsets: ["latin"],
  display: "swap",
});

export const metadata: Metadata = {
  title: "TCU AI Concierge",
  description:
    "Internal AI assistant for Technology Credit Union employees — governed by Azure Content Safety, PII redaction, and full audit logging.",
};

// Set [data-theme] on <html> before hydration so we never flash the wrong
// theme. Reads from localStorage("tcai.theme") with values "light" | "dark" |
// "system" (default). Kept tiny + dependency-free.
const themeBootstrapScript = `
  (function () {
    try {
      var t = localStorage.getItem('tcai.theme') || 'system';
      var resolved = t;
      if (t === 'system') {
        resolved = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
      }
      document.documentElement.setAttribute('data-theme', resolved);
      document.documentElement.setAttribute('data-theme-pref', t);
    } catch (e) { /* no-op */ }
  })();
`;

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      className={`${inter.variable} ${mono.variable} h-full antialiased`}
      suppressHydrationWarning
    >
      <head>
        <script dangerouslySetInnerHTML={{ __html: themeBootstrapScript }} />
      </head>
      <body className="min-h-full flex flex-col">{children}</body>
    </html>
  );
}
