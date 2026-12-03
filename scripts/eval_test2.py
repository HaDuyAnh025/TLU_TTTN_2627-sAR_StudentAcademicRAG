"""Chạy bộ chấm trên bộ riêng test2 (dev2 / test2). Mặc định chỉ kiểm cổng: KHÔNG truy hồi, KHÔNG gọi API.

  python scripts/eval_test2.py                                   # dev2: kiểm TEST2_FROZEN + index, in số câu
  python scripts/eval_test2.py --yes                             # dev2: chạy pipeline (gọi LLM + judge)
  python scripts/eval_test2.py --yes --retrieval-only            # dev2: chỉ truy hồi, không gọi LLM sinh
  python scripts/eval_test2.py --split test2 --final --yes       # test2: MỘT LẦN, chỉ để báo cáo

Ra: data/eval/runs/<thời gian>_<tập>/{summary.md, per_question.jsonl, retrieval_log.jsonl, config.json}
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rag.config import load_config  # noqa: E402
from rag.evaluation import test2_eval as V  # noqa: E402
from rag.evaluation import test2_set as S  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402
from rag.evaluation.retrieval_eval import ChunkIndex, check_index_gate, sha256_file  # noqa: E402
from rag.generation import e2e_eval as E  # noqa: E402
from rag.generation.llm import OpenAILLM, llm_config  # noqa: E402
from rag.pipeline import Pipeline  # noqa: E402

MAX_COST_USD = 1.0
FROZEN_COPY = ROOT / "docs" / "frozen" / "FROZEN_2026-11-29d.md"   # index theo docs/eval_plan_v2.md mục 5
PLAN = "docs/eval_plan_v2.md"
CHUNKS = ROOT / "data" / "processed" / "chunks"
RUNS = ROOT / "data" / "eval" / "runs"
LOCK = RUNS / "TEST2_RUN_LOCK.json"


def gates(split: str) -> tuple[list[dict], dict]:
    cfg = T.testset_config()
    rows = T.load_questions(cfg["paths"]["test2"])
    fz_path = S.frozen_path(cfg)
    if not fz_path.exists():
        raise SystemExit(f"Dừng: chưa có {fz_path} (gen_testset.py --freeze-test2)")
    fz = S.parse_frozen(fz_path)
    for name in T.TEST2_SPLITS:
        cur = S.fingerprint(rows, name)
        if (cur["n"], cur["sha256"]) != (fz[name]["n"], fz[name]["sha256"]):
            raise SystemExit(f"Dừng: tập {name} lệch TEST2_FROZEN.md (file n={fz[name]['n']} {fz[name]['sha256']}; hiện tại n={cur['n']} {cur['sha256']})")
    if not any(all(v["sha256"] in p.read_text(encoding="utf-8") for v in fz.values()) for p in (ROOT / "docs" / "frozen").glob("TEST2_FROZEN_*.md")):
        raise SystemExit("Dừng: docs/frozen/ không có bản TEST2_FROZEN chứa đúng 2 sha")
    ecfg = load_config("embedding")
    check_index_gate(CHUNKS / "FROZEN.md", ROOT / ecfg["usage_log"], CHUNKS, files=["c2_chunks.jsonl"])
    fz_sha = sha256_file(CHUNKS / "FROZEN.md")
    if not FROZEN_COPY.exists() or sha256_file(FROZEN_COPY) != fz_sha:
        raise SystemExit(f"Dừng: FROZEN.md hiện tại không phải bản {FROZEN_COPY.name}")
    if split == "test2":
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch", PLAN], cwd=ROOT, capture_output=True).returncode == 0
        if not tracked or subprocess.run(["git", "diff", "--quiet", "HEAD", "--", PLAN], cwd=ROOT).returncode != 0:
            raise SystemExit(f"Dừng: {PLAN} chưa được commit hoặc đang sửa dở")
    fp = S.fingerprint(rows, split)
    qs = sorted((r for r in rows if r["id"] in set(fp["ids"])), key=lambda r: r["id"])
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return qs, {"split": split, "n": fp["n"], "sha256": fp["sha256"], "frozen_md_sha": fz_sha, "git_head": head,
                "history_supported": V.accepts_history(Pipeline.answer)}


def take_lock(meta: dict, infra_retry: str | None) -> None:
    if LOCK.exists() and not infra_retry:
        raise SystemExit(f"Dừng: test2 đã chạy ({LOCK.read_text(encoding='utf-8')[:200]}). Chỉ chạy lại khi lỗi hạ tầng: --infra-retry LY_DO")
    log = json.loads(LOCK.read_text(encoding="utf-8")) if LOCK.exists() else {"runs": []}
    log["runs"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "reason": infra_retry or "chạy lần đầu", "sha256": meta["sha256"]})
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")


def run(qs: list[dict], meta: dict, modes: list[str], retrieval_only: bool, out: Path) -> None:
    base = llm_config()
    if base["retrieval"] != {"config": "c2", "mode": "hybrid"}:
        meta.setdefault("notes", []).append(f"Cấu hình retrieval khác hệ thống chính c2 + hybrid: {base['retrieval']}")
    meta["v2"] = V.preprocess_flags(base)
    if retrieval_only and (meta["v2"]["rewrite"] or meta["v2"]["normalize"] != "b0"):
        raise SystemExit(f"Dừng: viết lại / chuẩn hóa chỉ chạy trong answer(), --retrieval-only sẽ chấm sai truy vấn: {meta['v2']}")
    ix = ChunkIndex.load(CHUNKS / f"{base['retrieval']['config']}_chunks.jsonl")
    llm = None if retrieval_only else OpenAILLM(base)
    judge = None if retrieval_only else E.Judge(llm._get_client, ROOT / "data" / "processed" / "llm_usage.jsonl")
    from rag.retrieval.retriever import Retriever
    recorder = V.RecordingRetriever(Retriever())
    first, _ = V.build_pipeline(base, {} if retrieval_only else E.MODES[modes[0]], recorder, llm)
    if not retrieval_only:
        print("[warm-up]", first.warmup())
    out.mkdir(parents=True, exist_ok=True)
    per_q: dict[str, list[dict]] = {}
    retr: list[dict] = []
    cost = 0.0
    with (out / "per_question.jsonl").open("w", encoding="utf-8") as fq, (out / "retrieval_log.jsonl").open("w", encoding="utf-8") as fr:
        dump = lambda f, x: (f.write(json.dumps(x, ensure_ascii=False, default=str) + "\n"), f.flush())  # noqa: E731
        if retrieval_only:
            for q in qs:
                rr = V.retrieve_only(q, first, recorder, ix)
                retr.append(rr)
                dump(fr, rr)
        for mode in [] if retrieval_only else modes:
            pipe, last = V.build_pipeline(base, E.MODES[mode], recorder, llm)
            per_q[mode] = []
            for i, q in enumerate(qs, 1):
                rec, rr = V.evaluate_question(q, mode, pipe, last, recorder, ix, judge)
                per_q[mode].append(rec)
                dump(fq, rec)
                dump(fr, rr)
                if mode == modes[0]:
                    retr.append(rr)
                cost += rec["usage"].get("cost_usd") or 0
                if cost + judge.cost() > MAX_COST_USD:
                    raise SystemExit(f"Dừng: chi phí vượt {MAX_COST_USD} USD ({cost + judge.cost():.4f})")
                print(f"  [{mode} {i:2d}/{len(qs)}] {q['id']} {rec['expected']}->{rec['actual']}({rec['reason'] or '-'})")
    meta["run"] = out.name
    if not retrieval_only:
        meta.setdefault("notes", []).append(f"Chi phí trả lời {cost:.4f} USD + judge {judge.cost():.4f} USD; mô hình {base['model']}")
    (out / "summary.md").write_text(V.summary_md(meta, per_q, retr), encoding="utf-8")
    (out / "config.json").write_text(json.dumps({"meta": meta, "modes": modes, "retrieval_only": retrieval_only,
                                                 "llm_cfg": {k: (str(v) if isinstance(v, Path) else v) for k, v in base.items()}},
                                                ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Xong. {out / 'summary.md'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev2", choices=list(T.TEST2_SPLITS))
    ap.add_argument("--yes", action="store_true", help="chạy thật (mặc định chỉ kiểm cổng)")
    ap.add_argument("--retrieval-only", action="store_true", help="chỉ truy hồi, không gọi LLM sinh (chỉ dev2)")
    ap.add_argument("--modes", default="v5_fuzzy", help=f"các chế độ quyết định đa phiên bản, trong {list(E.MODES)}; mặc định hệ thống chính")
    ap.add_argument("--final", action="store_true", help="bắt buộc khi --split test2")
    ap.add_argument("--infra-retry", metavar="LY_DO", help="chạy lại test2 sau lỗi hạ tầng (ghi lý do vào khóa); không dùng để chạy lại vì kết quả")
    a = ap.parse_args()
    modes = [m for m in a.modes.split(",") if m]
    if not modes or not set(modes) <= set(E.MODES):
        raise SystemExit(f"--modes phải thuộc {list(E.MODES)}")
    if a.split == "test2" and not a.final:
        raise SystemExit("test2 chỉ chạy cuối để báo cáo: thêm --final. KHÔNG chỉnh tham số dựa trên kết quả test2.")
    if a.split == "test2" and a.retrieval_only:
        raise SystemExit("--retrieval-only chỉ dùng cho dev2 (test2 chỉ chạy một lần, đầy đủ).")
    qs, meta = gates(a.split)
    print(f"Cổng đạt: TEST2_FROZEN khớp ({a.split}: {meta['n']} câu, sha {meta['sha256'][:12]}…); index khớp FROZEN.md; "
          f"pipeline {'nhận' if meta['history_supported'] else 'KHÔNG nhận'} history ({sum(1 for q in qs if q.get('history'))} câu tiếp nối)")
    if not a.yes:
        print(f"Chưa chạy hệ thống. Thêm --yes để chạy ({'chỉ truy hồi' if a.retrieval_only else f'gọi LLM, trần {MAX_COST_USD} USD'}).")
        return
    if a.split == "test2":
        take_lock(meta, a.infra_retry)
    run(qs, meta, modes, a.retrieval_only, RUNS / (time.strftime("%Y%m%d-%H%M%S") + f"_{a.split}"))


if __name__ == "__main__":
    main()
