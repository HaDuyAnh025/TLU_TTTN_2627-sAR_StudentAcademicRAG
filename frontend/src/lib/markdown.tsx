import { CitationBadge } from "@/components/student/CitationBadge";
import type { Citation } from "./types";

type Block =
  | { type: "p"; text: string }
  | { type: "ol" | "ul"; items: string[] };

function parseBlocks(text: string): Block[] {
  const blocks: Block[] = [];
  // Mục "Nguồn:" do mô hình ghi ở cuối trùng với các thẻ nguồn bên dưới nên không hiển thị.
  const body = text.split(/\n\s*Nguồn:\s*(?:\n|$)/)[0];
  for (const raw of body.split("\n")) {
    const line = raw.trim().replace(/\*\*/g, "");
    if (!line) continue;
    const ordered = /^\d+\.\s+(.*)$/.exec(line);
    const bullet = /^[-•*]\s+(.*)$/.exec(line);
    const item = ordered ?? bullet;
    if (item) {
      const type = ordered ? "ol" : "ul";
      const last = blocks[blocks.length - 1];
      if (last?.type === type) last.items.push(item[1]);
      else blocks.push({ type, items: [item[1]] });
    } else {
      blocks.push({ type: "p", text: line });
    }
  }
  return blocks;
}

interface InlineProps {
  text: string;
  citations: ReadonlyArray<Citation>;
  selectedN: number | null;
  onSelect?: (n: number) => void;
}

function Inline({ text, citations, selectedN, onSelect }: InlineProps) {
  return (
    <>
      {text.split(/(\[\d+\])/g).map((part, i) => {
        const m = /^\[(\d+)\]$/.exec(part);
        if (!m) return part;
        const n = Number(m[1]);
        const citation = citations.find((c) => c.n === n);
        // Chỉ chèn ô số khi câu trả lời thực sự có nguồn số đó (khi đang hiện dần: ô tĩnh).
        if (!citation && citations.length > 0) return part;
        return (
          <CitationBadge
            key={i}
            n={n}
            title={citation?.title}
            selected={selectedN === n}
            onSelect={citation ? onSelect : undefined}
          />
        );
      })}
    </>
  );
}

export interface AnswerContentProps {
  text: string;
  citations: ReadonlyArray<Citation>;
  selectedN: number | null;
  onSelectCitation?: (n: number) => void;
}

/** Hiển thị câu trả lời: đoạn văn, danh sách đánh số và số trích dẫn [n] tương tác. */
export function AnswerContent({ text, citations, selectedN, onSelectCitation }: AnswerContentProps) {
  const blocks = parseBlocks(text);
  return (
    <div className="flex flex-col gap-3 text-body-lg text-text-primary">
      {blocks.map((block, i) => {
        const inline = (value: string) => (
          <Inline
            text={value}
            citations={citations}
            selectedN={selectedN}
            onSelect={onSelectCitation}
          />
        );
        if (block.type === "p") return <p key={i}>{inline(block.text)}</p>;
        const List = block.type;
        return (
          <List
            key={i}
            className={`space-y-2 pl-6 ${List === "ol" ? "list-decimal" : "list-disc"}`}
          >
            {block.items.map((item, j) => (
              <li key={j}>{inline(item)}</li>
            ))}
          </List>
        );
      })}
    </div>
  );
}
