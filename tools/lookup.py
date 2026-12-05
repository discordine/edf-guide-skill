#!/usr/bin/env python3
"""EDF攻略支援スキル用 対応表ルックアップ。

使い方:
  python3 lookup.py mission <作品> <クエリ> [--top N]
      クエリが数値のみ      -> オン番号/オフ番号の両方で検索（両方ヒットしうる）
      クエリが "DLC1-05" 形式 -> その番号で検索
      それ以外              -> ミッション名で検索（完全一致 > 部分一致 > 曖昧候補）
  python3 lookup.py ref <作品> <クエリ>
      参照ページ索引を対象/ページ名で検索（部分一致、なければ曖昧候補）
  python3 lookup.py pool <作品> <ミッション番号または名前>
      INF縛りで「前のミッションまで」に取得可能な武器レベルの上限を返す
      （EDF5/6: 進行順 本編→DLC1→DLC2 のINFERNO上限の累積最大値。
       EDF4.1: 本編は累積最大値、DLCは本編最終ミッション上限に固定）

出力は JSON。status は exact / candidates / ambiguous / not_found のいずれか。
exact 以外では自動確定せず、候補をユーザーに提示して確認すること（SKILL.md フロー2）。
"""
import csv
import difflib
import json
import re
import sys
import unicodedata
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent / "tables"


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    # EDF6のミッション名のダガー表記はWikiページにより † / ‡ が混在するため統一する
    s = s.replace("†", "‡")
    return re.sub(r"\s+", "", s).lower()


def bigrams(s: str) -> set:
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else {s}


def similarity(a: str, b: str) -> float:
    """文字bigramのJaccardとdifflib比率の平均。日本語の短い名前の誤字に強くする。"""
    ba, bb = bigrams(a), bigrams(b)
    jac = len(ba & bb) / len(ba | bb) if (ba | bb) else 0.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return (jac + ratio) / 2


def load_csv(name: str):
    path = BASE / name
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


MAX_LIST = 10  # candidates / ambiguous で返す候補の上限（総件数は total で返す）


def fuzzy(rows, key, query, top=5, threshold=0.30):
    """(候補リスト, 総件数) を返す。リストは top と MAX_LIST の小さい方で打ち切る。"""
    q = norm(query)
    scored = []
    for r in rows:
        s = similarity(q, norm(r[key]))
        if s >= threshold:
            scored.append((round(s, 3), r))
    scored.sort(key=lambda x: -x[0])
    total = len(scored)
    return [{"score": s, **r} for s, r in scored[:min(top, MAX_LIST)]], total


def capped(hits):
    """ambiguous 用: 先頭 MAX_LIST 件と総件数を返す。"""
    return hits[:MAX_LIST], len(hits)


def mission_lookup(work: str, query: str, top: int):
    rows = load_csv(f"{work}_missions.csv")
    if rows is None:
        return {"status": "not_found", "reason": f"{work} のミッション表がありません"}
    q = query.strip()

    # DLC番号 (例: DLC1-05)
    m = re.fullmatch(r"(?i)(DLC[12])[-ー ]?(\d{1,2})", q)
    if m:
        num = f"{m.group(1).upper()}-{int(m.group(2)):02d}"
        hits = [r for r in rows if r["オン番号"] == num]
        return {"status": "exact" if hits else "not_found", "results": hits}

    # 数値のみ -> オン/オフ両方で検索（番号のズレによる二重ヒットを許す）
    if re.fullmatch(r"\d{1,3}", q):
        n = f"{int(q):02d}"
        on = [dict(r, matched="オン番号") for r in rows if r["オン番号"] == n]
        off = [dict(r, matched="オフ番号") for r in rows if r["オフ番号"] == n]
        # オン番号とオフ番号が同一ミッションを指す場合（番号共通の作品など）は1件に畳む
        seen = set()
        hits = []
        for h in on + off:
            if h["URL"] not in seen:
                seen.add(h["URL"])
                hits.append(h)
        if len(hits) == 1:
            return {"status": "exact", "results": hits}
        if len(hits) > 1:
            top_hits, total = capped(hits)
            return {"status": "ambiguous",
                    "note": "オン番号とオフ番号の両方に該当します。どちらか確認してください",
                    "results": top_hits, "total": total}
        return {"status": "not_found", "results": []}

    # 名前検索
    qn = norm(q)
    exact = [r for r in rows if norm(r["ミッション名"]) == qn]
    if exact:
        return {"status": "exact", "results": exact}
    partial = [r for r in rows if qn in norm(r["ミッション名"]) or norm(r["ミッション名"]) in qn]
    if len(partial) == 1:
        return {"status": "exact", "via": "partial", "results": partial}
    if len(partial) > 1:
        top_hits, total = capped(partial)
        return {"status": "ambiguous", "via": "partial",
                "results": top_hits, "total": total}
    cands, total = fuzzy(rows, "ミッション名", q, top=top)
    if cands:
        return {"status": "candidates",
                "note": "完全一致なし。誤字の可能性があります。候補を提示して確認してください",
                "results": cands, "total": total}
    return {"status": "not_found", "results": []}


def pool_lookup(work: str, query: str):
    """INF縛りで「前のミッションまで」に取得可能な武器レベルの上限を返す。

    EDF5/EDF6: 進行順（本編→DLC1→DLC2）で、対象ミッションより前に来る
    全ミッションの INFERNO上限の累積最大値。ドロップ表のDLC行は
    オフ番号列に missions.csv のオン番号（DLC1-01 形式）をキーとして持つ。
    EDF4.1: 本編は累積最大値、DLCは本編最終ミッションのINFERNO上限で固定
    （4.1は本編最終上限＝ゲーム内最大レベルのため固定で足りる）。
    """
    drops = load_csv(f"{work}_drop_levels.csv")
    if drops is None:
        return {"status": "not_found", "reason": f"{work} のドロップ表がありません"}
    res = mission_lookup(work, query, 5)
    if res.get("status") != "exact":
        return {"status": res.get("status", "not_found"),
                "note": "ミッションを先に特定してください", "detail": res}
    m = res["results"][0]

    def inf_hi(d):
        v = (d.get("INFERNO上限") or "").strip()
        return int(v) if v.isdigit() else None

    def own_drop(d):
        return {"下限": d["INFERNO下限"], "上限": d["INFERNO上限"]} if d else None

    if work == "edf41":
        final_max = max(v for v in (inf_hi(d) for d in drops) if v is not None)
        if m["区分"] != "本編":
            return {"status": "exact", "mission": m, "max_weapon_level": final_max,
                    "note": "DLCは本編最終ミッションまでの武器を全部持っている想定"}
        if not (m["オフ番号"] or "").isdigit():
            return {"status": "exact", "mission": m, "max_weapon_level": None,
                    "note": "オフライン版のないミッション（オンライン専用）のためドロップ表にデータなし"}
        off = int(m["オフ番号"])
        prev = [d for d in drops if int(d["オフ番号"]) < off]
        maxlv = max((v for v in (inf_hi(d) for d in prev) if v is not None), default=0)
        own = next((d for d in drops if int(d["オフ番号"]) == off), None)
        return {"status": "exact", "mission": m, "max_weapon_level": maxlv,
                "note": "対象ミッションより前のミッションのINFERNOドロップ上限の累積最大値",
                "mission_drop_inferno": own_drop(own)}

    # EDF5 / EDF6: 本編行（オフ番号が数値）とDLC行（オフ番号列が DLCx-yy）を分ける
    main_rows = [d for d in drops if (d.get("オフ番号") or "").strip().isdigit()]
    dlc_rows = {}
    for d in drops:
        mm = re.fullmatch(r"(?i)(DLC[12])-(\d{1,2})", (d.get("オフ番号") or "").strip())
        if mm:
            dlc_rows[f"{mm.group(1).upper()}-{int(mm.group(2)):02d}"] = d
    main_final = max((v for v in (inf_hi(d) for d in main_rows) if v is not None), default=0)

    if m["区分"] == "本編":
        if not (m["オフ番号"] or "").isdigit():
            return {"status": "exact", "mission": m, "max_weapon_level": None,
                    "note": "オフライン版のないミッション（オンライン専用）のためドロップ表にデータなし"}
        off = int(m["オフ番号"])
        prev = [d for d in main_rows if int(d["オフ番号"]) < off]
        maxlv = max((v for v in (inf_hi(d) for d in prev) if v is not None), default=0)
        own = next((d for d in main_rows if int(d["オフ番号"]) == off), None)
        return {"status": "exact", "mission": m, "max_weapon_level": maxlv,
                "note": "対象ミッションより前のミッションのINFERNOドロップ上限の累積最大値",
                "mission_drop_inferno": own_drop(own)}

    # DLC: 本編全行 + 先行するDLC区分の全行 + 同区分の先行行 の累積最大
    cat = m["区分"]
    num = int(m["オン番号"].split("-")[1])
    order = ["DLC1", "DLC2"]
    vals = [main_final]
    for c in order:
        rows = [d for k, d in dlc_rows.items() if k.startswith(c + "-")]
        if order.index(c) < order.index(cat):
            vals += [v for v in (inf_hi(d) for d in rows) if v is not None]
        elif c == cat:
            vals += [v for v in (inf_hi(d) for d in rows
                          if int(d["オフ番号"].split("-")[1]) < num) if v is not None]
    own = dlc_rows.get(m["オン番号"])
    return {"status": "exact", "mission": m, "max_weapon_level": max(vals),
            "note": "進行順（本編→DLC1→DLC2）で対象ミッションより前の全ミッションのINFERNOドロップ上限の累積最大値",
            "mission_drop_inferno": own_drop(own)}


def ref_lookup(work: str, query: str, top: int):
    rows = load_csv(f"{work}_reference_pages.csv")
    if rows is None:
        return {"status": "not_found", "reason": f"{work} の参照ページ索引がありません"}
    qn = norm(query)
    hits = [r for r in rows if qn in norm(r["対象"]) or qn in norm(r["種別"]) or qn in norm(r["ページ名"])]
    if hits:
        return {"status": "exact", "results": hits}
    cands, total = fuzzy(rows, "対象", query, top=top)
    if cands:
        return {"status": "candidates", "results": cands, "total": total}
    return {"status": "not_found", "results": cands}


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(1)
    kind, work, query = sys.argv[1], sys.argv[2], sys.argv[3]
    top = 5
    if "--top" in sys.argv:
        top = int(sys.argv[sys.argv.index("--top") + 1])
    if kind == "mission":
        out = mission_lookup(work, query, top)
    elif kind == "pool":
        out = pool_lookup(work, query)
    elif kind == "ref":
        out = ref_lookup(work, query, top)
    else:
        print(__doc__)
        sys.exit(1)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
