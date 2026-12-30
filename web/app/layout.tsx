import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Weedz · Help spot invasive weeds in New Zealand",
  description:
    "Open-source invasive weed spotting for Aotearoa New Zealand. Label field photos to train open conservation AI.",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en-NZ">
      <body>{children}</body>
    </html>
  );
}
