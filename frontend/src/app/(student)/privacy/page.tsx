import type { Metadata } from "next";
import { PrivacyContent } from "@/components/student/PrivacyContent";

export const metadata: Metadata = {
  title: "Chính sách dữ liệu — Trợ lý Học vụ",
};

export default function PrivacyPage() {
  return <PrivacyContent />;
}
