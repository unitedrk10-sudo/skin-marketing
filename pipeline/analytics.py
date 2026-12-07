"""유입 데이터 분석 — 영업용 데이터셋·리포트 (기획서 12-3).

추적기(/api/export)의 일·링크·채널·국가별 집계를 글 메타데이터(content/site/tracked_links.json)·시술 분류
(config/procedures.yaml)와 합쳐 CSV 데이터셋과 요약 리포트를 만든다. 결과는 reports/analytics/ (git 제외).

    python -m pipeline.analytics report [--month 2026-10 | --days 90 | --from 2026-10-01 --to 2026-12-31]

측정 범위 (기획서 12-3 "시스템의 선"): 관심(방문) → 의도(등록기관 목록 클릭) → 도착(스폰서·파일럿 병원 사이트 클릭)까지.
병원 안의 상담·예약·결제(전환)는 병원 자체 측정 영역이며 여기서 추적하지 않는다. 수치는 영업·보고 자료일 뿐 요금은 정액.
"""

from __future__ import annotations

import argparse
import csv
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

from pipeline import tracker
from pipeline.common import ROOT, get_logger, load_yaml, run_cli

log = get_logger("analytics")

KIND_LABEL = {"registry": "의도(등록기관 목록)", "sponsor": "도착(스폰서 병원)", "pilot": "도착(파일럿 병원)",
              "clinic": "도착(주변 병원 목록)", "clinic_contact": "연락 채널(등록 기관 공식 채널)",
              "affiliate": "제휴(올리브영 구매 링크)", "other": "기타 링크"}
# 등록 기관 공식 채널(clinic_contact, 2026-11-30)은 채널 종류·지역 합산으로만 낸다 — 병원 이름을 링크 정보에 넣지 않으므로
# 병원별 영업 자료(clinic_clicks)에도 들어가지 않는다 (docs/clinic-contact-links-plan.md 2장 4).
# 주변 병원 목록(clinic)은 병원마다 링크가 있지만 리포트·CSV 에는 병원명 없이 글·지역·시술 단위 합산으로만 낸다.
# 병원별 수치는 `clinics` 명령의 별도 파일로만 낸다 (2026-11-10 운영자 결정: 광고 영업 자료로 사용 — clinic_clicks).
CSV_FIELDS = ["day", "week", "code", "kind", "contract", "sponsor_id", "draft_id", "slug", "title", "axis", "procedures", "attractions",
              "source", "country", "clicks", "unique_visitors", "channel"]


def reports_dir() -> Path:
    return ROOT / "reports" / "analytics"


def fetch(start: date, end: date) -> list[dict]:
    return tracker._request("GET", "/api/export", query={"from": start.isoformat(), "to": end.isoformat()})["rows"]


CATALOGS = ("procedures", "attractions")  # config/<이름>.yaml — 시술, 관광지·지역


def load_procedures() -> dict[str, dict]:
    return load_catalog("procedures")


def load_catalog(name: str) -> dict[str, dict]:
    out = {}
    for pid, p in (load_yaml(f"{name}.yaml").get(name) or {}).items():
        words = [str(k).strip().lower() for k in p.get("keywords", []) if str(k).strip()]
        pattern = re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(w) for w in words) + r")(?:e?s)?(?![a-z0-9])")
        out[pid] = {"name": p.get("name", pid), "pattern": pattern}
    return out


def tag(meta: dict, procedures: dict[str, dict]) -> list[str]:
    text = " ".join([meta.get("title") or "", meta.get("slug") or "", " ".join(meta.get("keywords") or [])])
    text = re.sub(r"[-_/]", " ", text.lower())
    return [pid for pid, p in procedures.items() if p["pattern"].search(text)] or ["other"]


def _week(day: str) -> str:
    y, w, _ = date.fromisoformat(day).isocalendar()
    return f"{y}-W{w:02d}"


def enrich(rows: list[dict], links: dict[str, dict], procedures: dict[str, dict],
           attractions: dict[str, dict] | None = None) -> list[dict]:
    """추적기 집계 행 + 글 메타데이터 + 시술 태그. 사람 클릭만 (봇·미리보기 제외)."""
    from pipeline.site import REGISTRY_URL
    by_code = {v["code"]: v for v in links.values() if v.get("code")}
    out = []
    for r in rows:
        if r.get("is_bot"):
            continue
        meta = by_code.get(r["code"]) or {"title": r.get("label") or "", "sponsor_id": r.get("sponsor_id")}
        kind = meta.get("kind") or ("sponsor" if r.get("sponsor_id")
                                    else "registry" if (r.get("target_url") or "").startswith(REGISTRY_URL) else "other")
        if kind == "sponsor" and meta.get("contract") == "pilot":
            kind = "pilot"
        out.append({"day": r["day"], "week": _week(r["day"]), "code": r["code"], "kind": kind,
                    "contract": meta.get("contract") or "", "sponsor_id": r.get("sponsor_id") or meta.get("sponsor_id") or "",
                    "draft_id": meta.get("draft_id", ""), "slug": meta.get("slug", ""), "title": meta.get("title", ""),
                    "axis": meta.get("axis", ""), "procedures": "|".join(tag(meta, procedures)),
                    "attractions": meta.get("attraction") or  # 병원 목록 링크는 그 정류장(관광지)으로 정확히
                                   "|".join(tag(meta, attractions if attractions is not None else load_catalog("attractions"))),
                    "source": r["source"], "country": r.get("country") or "XX",
                    "clicks": int(r["clicks"]), "unique_visitors": int(r.get("unique_visitors") or 0),
                    "channel": meta.get("channel", "")})
    return out


def published_counts(links: dict[str, dict], end: date) -> Counter:
    """기간 말까지 게시된 글 수 (추적 링크가 있는 글) — 글당 평균의 분모. 클릭 0 인 글도 센다."""
    counts = Counter()
    clinic_posts = set()
    for v in links.values():
        if v.get("placement") in ("route_ad", "clinic_contact"):
            continue  # 코스 광고 카드는 글이 아니라 자리 — 글당 평균 분모에서 뺀다 (클릭은 도착으로 센다)
        if not v.get("kind") or (v.get("date") or "0000")[:10] > end.isoformat():
            continue
        if v.get("placement") == "clinic_dir":
            clinic_posts.add(v.get("draft_id"))  # 병원마다 링크가 있으므로 글 수로 센다
            continue
        counts["pilot" if v["kind"] == "sponsor" and v.get("contract") == "pilot" else v["kind"]] += 1
    counts["clinic"] = len(clinic_posts)
    return counts


def analyze(rows: list[dict], links: dict[str, dict], procedures: dict[str, dict], end: date) -> dict:
    kinds = Counter()
    by_proc = defaultdict(Counter)
    by_place = defaultdict(Counter)
    by_post = defaultdict(lambda: {"clicks": 0, "unique": 0})
    by_source, by_country = defaultdict(Counter), Counter()
    by_week = defaultdict(Counter)
    by_channel = Counter()
    for r in rows:
        kinds[r["kind"]] += r["clicks"]
        if r["kind"] == "clinic_contact":
            by_channel[r.get("channel") or "other"] += r["clicks"]
        for pid in r["procedures"].split("|"):
            by_proc[pid][r["kind"]] += r["clicks"]
        for aid in (r.get("attractions") or "other").split("|"):
            if aid != "other":
                by_place[aid][r["kind"]] += r["clicks"]
        post = by_post[(r["kind"], r["title"] or r["code"], r["sponsor_id"])]
        post["clicks"] += r["clicks"]
        post["unique"] += r["unique_visitors"]
        by_source[r["source"]][r["kind"]] += r["clicks"]
        by_country[r["country"]] += r["clicks"]
        by_week[r["week"]][r["kind"]] += r["clicks"]
    posts = published_counts(links, end)
    total = sum(kinds.values())
    return {
        "total": total, "kinds": kinds, "posts": posts,
        "per_post": {k: (kinds[k] / posts[k] if posts[k] else None) for k in ("registry", "sponsor", "pilot", "clinic")},
        "ai": _sum(by_source.get("ai", Counter())),
        "by_procedure": sorted(((procedures.get(p, {}).get("name", "Other" if p == "other" else p), c)
                                for p, c in by_proc.items()), key=lambda x: -_sum(x[1])),
        "by_attraction": sorted((((load_catalog("attractions").get(a) or {}).get("name", a), c)
                                 for a, c in by_place.items()), key=lambda x: -_sum(x[1])),
        "by_post": sorted(((k, v) for k, v in by_post.items()), key=lambda x: -x[1]["clicks"]),
        "by_source": sorted(by_source.items(), key=lambda x: -_sum(x[1])),
        "by_country": by_country.most_common(20),
        "by_week": sorted(by_week.items()),
        "by_channel": by_channel.most_common(),
    }


def _sum(c: Counter) -> int:
    return sum(c.values())


def _avg(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _pct(part: int, total: int) -> str:
    return f"{round(part * 100 / total)}%" if total else "-"


def render(result: dict, start: date, end: date) -> str:
    k, total = result["kinds"], result["total"]
    arrivals = k["sponsor"] + k["pilot"]
    lines = [f"# 유입 데이터 분석 {start} ~ {end}", "",
             "측정 범위: 관심 → **의도**(등록기관 목록 클릭) → **도착**(스폰서·파일럿 병원 사이트, 주변 병원 목록의 병원 "
             "사이트 클릭). 병원 안의 전환(상담·예약·결제)은 병원 자체 측정 영역. 봇·미리보기 제외.", "",
             "## 요약", "| 항목 | 값 |", "|---|---|",
             f"| 전체 클릭 (사람) | {total} |",
             f"| 의도: 등록기관 목록 클릭 | {k['registry']} |",
             f"| 도착: 스폰서 병원 사이트 | {k['sponsor']} |",
             f"| 도착: 파일럿 병원 사이트 | {k['pilot']} |",
             f"| 도착: 주변 병원 목록 → 병원 사이트 (전체 병원 합산) | {k['clinic']} |",
             f"| 연락 채널: 등록 기관 공식 예약·상담 채널 (채널 종류 합산) | {k['clinic_contact']} |",
             f"| AI 검색 답변(ChatGPT·Perplexity·Gemini 등)에서 넘어온 클릭 | {result['ai']} ({_pct(result['ai'], total)}) |", "",
             "## 영업 벤치마크 (글당 평균)", "| 글 종류 | 게시 글 수 | 기간 클릭 | 글당 평균 |", "|---|---|---|---|"]
    for kind in ("registry", "sponsor", "pilot", "clinic"):
        lines.append(f"| {KIND_LABEL[kind]} | {result['posts'][kind]} | {k[kind]} | {_avg(result['per_post'][kind])} |")
    lines += ["", "- 중립 글 1개가 평균 몇 명을 '병원 찾기'로 보냈는지(의도)와, 스폰서·파일럿 글 1개가 평균 몇 명을 "
              "병원 사이트에 도착시켰는지(도착)를 비교한다. 병원 제안서의 '글 1개당 예상 도착 수' 근거.",
              f"- 도착 합계 {arrivals} (병원이 GA4 등에서 utm_source=skinbound 로 직접 확인 가능).", "",
              "## 시술별 관심도 (시술 = config/procedures.yaml 키워드 분류)",
              "| 시술 | 의도 | 도착(스폰서) | 도착(파일럿) | 도착(병원 목록) | 합계 |", "|---|---|---|---|---|---|"]
    lines += [f"| {name} | {c['registry']} | {c['sponsor']} | {c['pilot']} | {c['clinic']} | {_sum(c)} |"
              for name, c in result["by_procedure"]] or ["| - | 0 | 0 | 0 | 0 | 0 |"]
    lines += ["", "## 관광지·지역별 (여행 글이 병원 찾기·병원 도착으로 이어진 정도, config/attractions.yaml 분류)",
              "| 관광지·지역 | 의도 | 도착(스폰서·파일럿) | 도착(병원 목록, 전체 병원 합산) | 합계 |", "|---|---|---|---|---|"]
    lines += [f"| {name} | {c['registry']} | {c['sponsor'] + c['pilot']} | {c['clinic']} | {_sum(c)} |"
              for name, c in result["by_attraction"]] or ["| - | 0 | 0 | 0 | 0 |"]
    lines += ["", "## 글별 (상위 30)", "| 종류 | 글 | 병원 | 클릭 | 하루 고유 방문 합계 |", "|---|---|---|---|---|"]
    lines += [f"| {KIND_LABEL.get(kind, kind)} | {title} | {sponsor or '-'} | {v['clicks']} | {v['unique']} |"
              for (kind, title, sponsor), v in result["by_post"][:30]] or ["| - | - | - | 0 | 0 |"]
    lines += ["", "## 채널별", "| 채널 | 의도 | 도착 | 합계 | 비율 |", "|---|---|---|---|---|"]
    lines += [f"| {tracker.SOURCE_LABEL.get(s, s)} | {c['registry']} | {c['sponsor'] + c['pilot'] + c['clinic']} | {_sum(c)} | {_pct(_sum(c), total)} |"
              for s, c in result["by_source"]] or ["| - | 0 | 0 | 0 | - |"]
    if result.get("by_channel"):
        lines += ["", "## 연락 채널 종류별 (등록 기관 전체 합산 — 병원별 수치는 내지 않는다)", "| 채널 | 클릭 |", "|---|---|"]
        lines += [f"| {ch} | {n} |" for ch, n in result["by_channel"]]
    lines += ["", "## 국가별 (상위 20)", "| 국가 | 클릭 | 비율 |", "|---|---|---|"]
    lines += [f"| {c} | {n} | {_pct(n, total)} |" for c, n in result["by_country"]] or ["| - | 0 | - |"]
    lines += ["", "## 주별 추이", "| 주 | 의도 | 도착(스폰서) | 도착(파일럿) |", "|---|---|---|---|"]
    lines += [f"| {w} | {c['registry']} | {c['sponsor']} | {c['pilot']} |" for w, c in result["by_week"]] or ["| - | 0 | 0 | 0 |"]
    lines += ["", "## 읽는 법·주의",
              "- 클릭 수는 링크를 누른 요청 수, 고유 방문은 하루 단위 합계(여러 날 방문한 사람은 여러 번 셈).",
              "- 앱 내 브라우저는 리퍼러를 안 보내는 경우가 있어 일부가 '직접/앱'으로 잡힌다.",
              "- 파일럿(무상) 병원 수치는 소수 병원의 초기 자료다. 영업 자료로 쓸 때 기간·병원 수·글 수를 함께 밝히고 "
              "특정 병원명을 다른 병원 제안서에 넣지 않는다 (병원 동의 없는 공개 금지).",
              "- 주변 병원 목록 클릭은 목록의 모든 병원에 똑같이 건 링크의 **합산**이다. 병원별 수치는 영업 자료에 쓰지 않는다 "
              "(무료로 보낸 유입을 근거로 계약하면 송객 대가로 보일 수 있다 — 변호사 확인 전까지).",
              "- 요금은 정액 — 이 수치로 클릭·환자 수 연동 과금을 하지 않는다 (의료법 §27③)."]
    return "\n".join(lines) + "\n"


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)


def summary_line(result: dict, name: str) -> str:
    k = result["kinds"]
    top = ", ".join(f"{n} {_sum(c)}" for n, c in result["by_procedure"][:3]) or "-"
    return (f"📊 유입 분석 {name}: 의도(등록기관) {k['registry']} · 도착(스폰서 {k['sponsor']} / 파일럿 {k['pilot']}"
            f" / 병원 목록 {k['clinic']})"
            f" · 시술 상위: {top}")


def run(start: date, end: date, name: str) -> tuple[Path, dict]:
    from pipeline.site import load_tracked_links
    links = load_tracked_links()
    procedures = load_procedures()
    rows = enrich(fetch(start, end), links, procedures, load_catalog("attractions"))
    result = analyze(rows, links, procedures, end)
    out = reports_dir()
    write_csv(rows, out / f"{name}.csv")
    (out / f"{name}.md").write_text(render(result, start, end), encoding="utf-8")
    return out / f"{name}.md", result


def clinic_clicks(raw_rows: list[dict], links: dict[str, dict]) -> list[dict]:
    """주변 병원 목록에서 병원별로 병원 사이트로 넘어간 클릭 (사람만). 같은 병원이 여러 글에 있으면 합친다.
    2026-11-10 운영자 결정으로 광고 영업 자료에 쓴다. 지키는 선: 요금은 정액이고 이 숫자와 연동하지 않는다,
    측정은 병원 사이트 도착까지(예약·내원은 모른다), 목록의 포함·순서는 이 숫자나 계약과 무관하다."""
    by_code = {v["code"]: v for v in links.values() if v.get("code") and v.get("kind") == "clinic" and v.get("clinic")}
    out: dict[str, dict] = {}
    for r in raw_rows:
        meta = by_code.get(r.get("code"))
        if not meta or r.get("is_bot"):
            continue
        c = out.setdefault(meta["clinic"], {"clinic": meta["clinic"], "clicks": 0, "unique": 0, "posts": set(), "areas": set(),
                                            "countries": Counter(), "sources": Counter(), "days": set()})
        n = int(r["clicks"])
        c["clicks"] += n
        c["unique"] += int(r.get("unique_visitors") or 0)
        c["posts"].add(meta.get("title") or meta.get("draft_id") or "")
        c["areas"].add(meta.get("attraction") or "")
        c["countries"][r.get("country") or "XX"] += n
        c["sources"][r["source"]] += n
        c["days"].add(r["day"])
    return sorted(out.values(), key=lambda c: (-c["clicks"], c["clinic"]))


def render_clinics(rows: list[dict], start: date, end: date) -> str:
    total = sum(c["clicks"] for c in rows)
    lines = [f"# 병원별 사이트 이동 클릭 {start} ~ {end}", "",
             "주변 병원 목록(공공데이터 기준 전부·거리순)에서 각 병원 공식 사이트로 넘어간 클릭입니다. 이름으로 알 수 있는 봇·미리보기는 뺐습니다.",
             "목록의 링크를 차례로 여는 자동 방문이 일부 섞여 있을 수 있어 사람 수의 상한입니다 (2026-11-10 운영자 결정: 따로 거르지 않고 쌓으며 지켜본다). "
             "병원은 자기 애널리틱스의 utm_source 로 실제 도착을 확인할 수 있습니다.", "",
             "**쓸 때 지킬 것**",
             "- 광고 요금은 정액입니다. 이 숫자에 연동해 요금을 정하거나 \"환자 ○명\"을 약속하지 않습니다 (의료법 §27③).",
             "- 측정은 병원 사이트 도착까지입니다. 예약·상담·내원은 알 수 없고, 그렇게 말하지 않습니다.",
             "- 광고를 해도 목록의 포함 여부·순서는 바뀌지 않는다고 함께 알립니다.",
             "- 병원에는 그 병원 줄만 보여 줍니다. 다른 병원 이름과 숫자는 주지 않습니다.", "",
             f"병원 {len(rows)}곳 · 클릭 {total}", "",
             "| 병원 | 클릭 | 하루 고유 합계 | 클릭 있던 날 | 지역(관광지) | 글 수 | 나라 (상위 3) | 유입 (상위 2) |",
             "|---|---|---|---|---|---|---|---|"]
    for c in rows:
        top = lambda counter, n: ", ".join(f"{k} {v}" for k, v in counter.most_common(n))  # noqa: E731
        lines.append(f"| {c['clinic']} | {c['clicks']} | {c['unique']} | {len(c['days'])} | {', '.join(sorted(a for a in c['areas'] if a)) or '-'} "
                     f"| {len(c['posts'])} | {top(c['countries'], 3)} | {', '.join(f'{tracker.SOURCE_LABEL.get(k, k)} {v}' for k, v in c['sources'].most_common(2))} |")
    if not rows:
        lines.append("| - | 0 | 0 | 0 | - | 0 | - | - |")
    return "\n".join(lines) + "\n"


def run_clinics(start: date, end: date, name: str) -> tuple[Path, list[dict]]:
    from pipeline.site import load_tracked_links
    rows = clinic_clicks(fetch(start, end), load_tracked_links())
    out = reports_dir()
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"clinics-{name}.md"  # reports/ 는 git 제외 — 병원명이 들어간 파일은 여기에만
    path.write_text(render_clinics(rows, start, end), encoding="utf-8")
    return path, rows


def period(args) -> tuple[date, date, str]:
    if args.start and args.end:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        return start, end, f"{start}_{end}"
    if args.days:
        end = date.today() - timedelta(days=1)
        start = end - timedelta(days=args.days - 1)
        return start, end, f"{start}_{end}"
    month = args.month or (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    start, end = tracker.month_range(month)
    return start, end, month


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="유입 데이터 분석 (영업용)")
    parser.add_argument("cmd", choices=["report", "clinics"])
    parser.add_argument("--month", help="YYYY-MM (기본: 지난달)")
    parser.add_argument("--days", type=int)
    parser.add_argument("--from", dest="start")
    parser.add_argument("--to", dest="end")
    args = parser.parse_args(argv)
    if not tracker.configured():
        log.info("추적기 미설정 — 분석 건너뜀")
        return 0
    start, end, name = period(args)
    if args.cmd == "clinics":  # 병원별 클릭 — 영업 자료 (2026-11-10)
        path, rows = run_clinics(start, end, name)
        print(f"병원 {len(rows)}곳 · 클릭 {sum(c['clicks'] for c in rows)} ({start} ~ {end})")
        for c in rows[:10]:
            print(f"- {c['clinic']}: {c['clicks']}")
        print(f"- 파일: {path}")
        return 0
    path, result = run(start, end, name)
    if result["total"]:
        print(summary_line(result, name))
        print(f"- 리포트: {path} (+ 데이터셋 {path.with_suffix('.csv').name})")
    else:
        log.info("기간 내 클릭 없음 — %s", path)
    return 0


if __name__ == "__main__":
    run_cli("analytics", main)
