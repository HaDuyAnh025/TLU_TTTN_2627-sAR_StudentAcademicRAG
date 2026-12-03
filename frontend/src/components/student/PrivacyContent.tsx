"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { STATIC_PRIVACY_INFO, getPrivacyInfo } from "@/services/privacy.service";
import type { PrivacyInfo } from "@/services/privacy.service";

export function PrivacyContent() {
  const [info, setInfo] = useState<PrivacyInfo>(STATIC_PRIVACY_INFO);

  useEffect(() => {
    let cancelled = false;
    getPrivacyInfo().then((remote) => {
      if (!cancelled && remote) setInfo(remote);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <div className="mx-auto w-full max-w-chat px-6 py-10 lg:py-14">
      <h1 className="text-h1 text-text-primary">{info.title}</h1>
      {info.updated_at ? (
        <p className="mt-1 text-caption text-text-muted">Cập nhật: {info.updated_at}</p>
      ) : null}
      {info.sections.map((section) => (
        <section key={section.heading} className="mt-6">
          <h2 className="text-h2 text-text-primary">{section.heading}</h2>
          {section.paragraphs.map((paragraph) => (
            <p key={paragraph} className="mt-2 text-body-lg text-text-secondary">
              {paragraph}
            </p>
          ))}
        </section>
      ))}
      <p className="mt-8">
        <Link href="/" className="text-body font-semibold text-brand-navy underline">
          Về trang tra cứu
        </Link>
      </p>
    </div>
  );
}
