"""7. 주간 리포트 — 일요일 저녁 한 번 (Hermes 크론). 2026-11-17: 요약 + 그래프만 보내고 나머지는 상세로.

  - 요약 (텔레그램): 숫자마다 "전주 → 이번 주 (증감)" — 글 조회·구글 노출·링크 클릭·Threads·AI 조회·제휴 클릭·대기 명단,
    많이 오른 글·내린 글, 할 일. 직접 두 주를 조회하지 못하는 숫자는 지난 리포트 때 저장한 값과 비교한다
    (content/reports/weekly_metrics.json).
  - 상세 (reports/weekly/<주차>.md, 텔레그램 "리포트 상세"): 파이프라인 현황(초안·검수 등급·승인·게시), 링크 유입 채널·상위 링크
    (월요일에 따로 가던 링크 유입 리포트를 여기로 합침), SNS·검색·AI·수요 상위 등 전체 줄.

    python -m pipeline.07_report [--days 7]      # 요약 출력 + 저장
    python -m pipeline.07_report --detail        # 가장 최근 리포트의 상세
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from pipeline.common import ROOT, STATES, content_dir, draft_dirs, get_logger, iso_week, load_draft, load_json, log_dir, run_cli

log = get_logger("07_report")

GRADE_ICON = {"pass": "✅", "caution": "⚠️", "block": "⛔", "pending": "⏳"}


def _since(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _at(value: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


def _recent(value: str | None, since: datetime) -> bool:
    at = _at(value)
    return bool(at and at >= since)


def collect(days: int = 7) -> dict:
    since = _since(days)
    created, grades, revisions, moves, posts = 0, Counter(), 0, Counter(), Counter()
    for state in STATES[1:]:
        for path in draft_dirs(state):
            draft = load_draft(path)
            if _recent(draft.get("created_at"), since):
                created += 1
                review = path / "review.json"
                if review.exists():
                    grades[load_json(review).get("grade", "pending")] += 1
            revisions += sum(1 for r in draft.get("revisions", []) if not r.get("auto") and _recent(r.get("at"), since))
            history = path / "history.json"
            for ev in load_json(history) if history.exists() else []:
                if _recent(ev.get("at"), since):
                    moves[ev["to"]] += 1
            log_file = path / "publish_log.json"
            for ch, rec in (load_json(log_file) if log_file.exists() else {}).items():
                if _recent(rec.get("at"), since):
                    posts[ch] += 1
    waiting = {"drafts": len(draft_dirs("drafts")), "rendered": len(draft_dirs("rendered")),
               "ready_to_publish": len(draft_dirs("ready_to_publish"))}
    return {"days": days, "created": created, "grades": grades, "revisions": revisions, "moves": moves,
            "posts": posts, "waiting": waiting, "agreement": agreement(since.date())}


def agreement(since: date) -> tuple[int, int]:
    path = log_dir() / "review_agreement.csv"
    if not path.exists():
        return 0, 0
    rows = [r for r in csv.DictReader(path.open(encoding="utf-8")) if r.get("date", "") >= since.isoformat() and r.get("human_decision") != "auto"]
    return sum(int(r.get("agree") or 0) for r in rows), len(rows)


STAGES = ["1단계 (1~4주): 전부 사람 검수", "2단계 (5~8주): ⚠️·⛔ 전부 + ✅ 20% 무작위",
          "3단계 (9주~): ⚠️·⛔ 전부 + ✅ 10% 무작위",
          "4단계 (2026-11-10 운영자 결정): ⚠️·⛔ 전부, ✅ 는 전부 자동 승인"]  # 기획서 6-0 신뢰 단계 — ⚠️·⛔·스폰서·사람 확인 항목은 계속 사람


def trust_check(today: date | None = None) -> list[str]:
    """4주마다 신뢰 단계 점검 (channels.yaml review.trust_start, 2026-10-15). 그 4주 동안의 자동 등급 ↔ 사람 판단.
    점검 주가 아니면 빈 목록. 단계 전환은 사람이 정한다 — 여기서는 숫자와 권고만."""
    from pipeline.common import load_yaml
    cfg = (load_yaml("channels.yaml").get("review") or {})
    if not cfg.get("trust_start"):
        return []
    today = today or date.today()
    start = date.fromisoformat(str(cfg["trust_start"]))
    every = int(cfg.get("check_weeks", 4)) * 7
    elapsed = (today - start).days + 1
    if elapsed < every or elapsed % every >= 7:  # 4주가 찬 그 주의 리포트에서만
        return []
    k = elapsed // every
    since, until = start + timedelta(days=every * (k - 1)), start + timedelta(days=every * k - 1)
    path = log_dir() / "review_agreement.csv"
    period = [r for r in csv.DictReader(path.open(encoding="utf-8"))
              if since.isoformat() <= r.get("date", "") <= until.isoformat()] if path.exists() else []
    rows = [r for r in period if r["human_decision"] != "auto"]  # 자동 승인은 사람 판단이 아니다
    if not rows:
        return [f"🧭 신뢰 단계 점검 ({k * 4}주차): 검수 기록 없음"]
    grades = Counter(r["auto_grade"] for r in rows)
    agree = sum(int(r.get("agree") or 0) for r in rows)
    missed = [r["draft_id"] for r in rows if r["auto_grade"] == "pass" and r["human_decision"] != "approve"]
    caution_ok = sum(1 for r in rows if r["auto_grade"] == "caution" and r["human_decision"] == "approve")
    current = int(cfg.get("trust_stage", 1))
    stage = STAGES[current - 1]
    lines = [f"🧭 신뢰 단계 점검 ({k * 4}주차, {since:%m/%d}~{until:%m/%d}) — 지금: {stage}",
             f"   검수 {len(rows)}건 · 자동 등급 ✅{grades['pass']} ⚠️{grades['caution']} ⛔{grades['block']} · "
             f"자동-사람 일치 {agree}/{len(rows)} ({round(agree * 100 / len(rows))}%)",
             f"   ✅ 인데 사람이 고치거나 폐기: {len(missed)}건" + (f" ({', '.join(m[:10] for m in missed[:3])})" if missed else ""),
             f"   ⚠️ 인데 그대로 승인: {caution_ok}건 (많으면 ⚠️ 기준이 넓다는 뜻 — 기준 조정 검토)"]
    if autos := sum(1 for r in period if r["human_decision"] == "auto"):
        undone = sum(1 for r in rows if r["human_decision"] == "auto_undone")
        lines.append(f"   🤖 자동 승인 {autos}건 · 그중 사람이 되돌리거나 폐기 {undone}건")
    nxt = STAGES[min(current, len(STAGES) - 1)]
    if missed:
        lines.append(f"   → 권고: 단계 유지 (✅ 에서 놓친 것이 있음). 놓친 항목을 규칙에 추가")
    elif current < len(STAGES):
        lines.append(f"   → 권고: 다음 단계 가능 — {nxt}. 전환은 사람이 결정 (개발 세션에서 반영)")
    return lines


def link_stats() -> tuple[dict, dict] | None:
    """추적 링크 클릭: (지난 일~토, 그 전 주). 추적기 미설정·실패면 None."""
    try:
        from pipeline import tracker
        if not tracker.configured():
            return None
        end = date.today() - timedelta(days=1)
        return tracker.stats(end - timedelta(days=6), end), tracker.stats(end - timedelta(days=13), end - timedelta(days=7))
    except Exception as e:  # noqa: BLE001
        log.warning("유입 집계 실패: %s", e)
        return None


def metrics_file():
    return content_dir() / "reports" / "weekly_metrics.json"


def headline(trend_data: dict | None, links: tuple[dict, dict] | None, today: date | None = None) -> dict[str, tuple]:
    """요약에 쓰는 숫자: {이름: (전주, 이번 주)}. 못 읽은 항목은 빠지고, 전주를 직접 조회할 수 없는 항목은 (None, 이번 주)."""
    today = today or date.today()
    end = today - timedelta(days=1)
    this, last = (end - timedelta(days=6), end), (end - timedelta(days=13), end - timedelta(days=7))

    def from_trend():
        if not trend_data:
            return {}
        w, v = trend_data["windows"][-1], trend_data["windows"][-2]
        got = {"requests": (v["new"] + v["existing"], w["new"] + w["existing"]), "home": (v["home"], w["home"])}
        if trend_data.get("rum") is not None:
            got["views"] = (trend_data.get("rum_prev"), trend_data["rum"])
        return got

    def from_google():
        from pipeline import search_console
        if not search_console.gsc_configured():
            return {}
        g = search_console.gsc_stats(7, today)
        return {"impressions": (g["previous"]["impressions"], g["totals"]["impressions"]),
                "search_clicks": (g["previous"]["clicks"], g["totals"]["clicks"])}

    def from_links():
        return {"link_clicks": (links[1]["totals"]["clicks"], links[0]["totals"]["clicks"])} if links else {}

    def from_affiliates():
        from pipeline import affiliates, analytics, tracker
        codes = {v["code"] for v in affiliates.tracked().values() if v.get("code")} if affiliates.settings() else set()
        if not codes or not tracker.configured():
            return {}

        def count(span):
            return sum(int(r.get("clicks") or 0) for r in analytics.fetch(*span) if r.get("code") in codes and not r.get("is_bot"))
        return {"affiliate_clicks": (count(last), count(this))}

    def from_threads():
        from pipeline import social
        if not social.active(today):  # 2026-12-01 Threads 종료 (text_social.until) — 끝난 채널 숫자는 요약에 안 낸다
            return {}
        return {"threads_views": (None, social.threads_reactions(7).get("views", 0))}

    def from_ai():
        from pipeline import ai_traffic

        def live(span):
            return sum(ai_traffic.crawls(*span)["live"].values())
        return {"ai_live": (live(last), live(this)),
                "ai_visits": (ai_traffic.referrals(*last)["total"], ai_traffic.referrals(*this)["total"])}

    def from_waitlist():
        from pipeline import tracker
        if not tracker.configured():
            return {}
        days = {r["day"]: r["n"] for r in tracker.waitlist().get("by_day", [])}

        def new(span):
            return sum(n for day, n in days.items() if span[0].isoformat() <= day <= span[1].isoformat())
        return {"waitlist_new": (new(last), new(this))} if days else {}

    out: dict[str, tuple] = {}
    for name, fn in (("글 추세", from_trend), ("구글 검색", from_google), ("링크 클릭", from_links), ("제휴 클릭", from_affiliates),
                     ("Threads", from_threads), ("AI 조회", from_ai), ("대기 명단", from_waitlist)):
        try:
            out.update(fn())
        except Exception as e:  # noqa: BLE001 — 한 항목이 실패해도 요약은 나간다
            log.warning("%s 집계 실패: %s", name, e)
    return out


def with_history(numbers: dict[str, tuple], today: date | None = None) -> dict[str, tuple]:
    """이번 주 숫자를 쌓고, 전주를 직접 못 읽은 항목(Threads 조회 등)은 지난 리포트 때 쌓은 값으로 채운다."""
    today = today or date.today()
    f = metrics_file()
    saved = load_json(f) if f.exists() else {}
    before = saved.get(iso_week(today - timedelta(days=7)), {})
    saved[iso_week(today)] = {k: now for k, (_, now) in numbers.items()}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(saved, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    return {k: (before.get(k) if prev is None else prev, now) for k, (prev, now) in numbers.items()}


def change(pair: tuple, plus: bool = False) -> str:
    """"19 → 31 (+12)". 전주를 모르면 "– → 31". plus=True 는 그 주에 새로 생긴 수 ("+0 → +1")."""
    prev, now = pair
    show = (lambda n: f"+{n}") if plus else str
    if prev is None:
        return f"– → {show(now)}"
    diff = now - prev
    return f"{show(prev)} → {show(now)}" + ("" if plus else f" ({'+' if diff > 0 else '−' if diff < 0 else '±'}{abs(diff)})")


def summary(data: dict, numbers: dict[str, tuple], trend_data: dict | None, checks: list[str], today: date | None = None) -> str:
    """텔레그램으로 가는 요약 — 숫자마다 전주 → 이번 주."""
    from pipeline import trend
    today = today or date.today()
    end = today - timedelta(days=1)
    lines = [f"[주간 리포트 {iso_week(today)} · {end - timedelta(days=6):%m/%d}~{end:%m/%d} · 전주 → 이번 주]"]
    n = numbers
    warn = trend.bot_suspect(trend_data) if trend_data else ""
    if "views" in n:
        lines.append(f"👀 글 조회 {change(n['views'])} (JS 집계, 사람에 가까움)")
    if "requests" in n:
        lines.append(f"   서버 요청 {change(n['requests'])} · 홈 {change(n['home'])}")
    if warn:
        lines.append("   " + warn)
    if trend_data and trend_data["windows"][-1]["new_posts"]:
        last = trend_data["windows"][-1]
        lines.append(f"🆕 새 글 {last['new_posts']}편 · 서버 요청 {last['new']}")
    if not trend_data:
        lines.append("👀 글 조회: 숫자를 읽지 못함 (Cloudflare 연결 확인)")
    if "impressions" in n:
        lines.append(f"🔍 구글 노출 {change(n['impressions'])} · 클릭 {change(n['search_clicks'])} (3일 전까지)")
    if "link_clicks" in n:
        lines.append(f"🔗 링크 클릭 {change(n['link_clicks'])}")
    if "affiliate_clicks" in n:
        lines.append(f"🛍 제휴 클릭 {change(n['affiliate_clicks'])}")
    if "threads_views" in n:
        lines.append(f"💬 Threads 조회 {change(n['threads_views'])}")
    if "ai_live" in n:
        lines.append(f"🤖 AI 실시간 조회 {change(n['ai_live'])} · AI 답변에서 온 방문 {change(n['ai_visits'])}")
    if "waitlist_new" in n:
        lines.append(f"📮 대기 명단 가입 {change(n['waitlist_new'], plus=True)}")
    if trend_data and not warn:  # 봇이 의심되는 주는 글별 증감이 뜻이 없다
        up, down = trend.movers(trend_data)
        lines += [f"📈 {r['views'][-2]} → {r['views'][-1]}  {r['title'][:trend.TITLE_CHARS]}" for r in up]
        lines += [f"📉 {r['views'][-2]} → {r['views'][-1]}  {r['title'][:trend.TITLE_CHARS]}" for r in down]
    w = data["waiting"]
    todo = [f"{label} {w[key]}" for key, label in (("drafts", "검수"), ("rendered", "영상 확인"), ("ready_to_publish", "게시 키트")) if w[key]]
    lines.append("⏳ 할 일: " + (" · ".join(todo) if todo else "없음"))
    return "\n".join(lines + checks + ['자세한 숫자: "리포트 상세"'])


DETAIL_MARK = "\n— 상세 —\n"


def detail_text() -> str:
    """가장 최근 주간 리포트의 상세 (텔레그램 "리포트 상세")."""
    files = sorted((ROOT / "reports" / "weekly").glob("*-W??.md"))
    if not files:
        return "저장된 주간 리포트가 없습니다"
    return files[-1].read_text(encoding="utf-8").split(DETAIL_MARK, 1)[-1].strip()


def extras(trend_data: dict | None = None, links: tuple[dict, dict] | None = None) -> list[str]:
    """블로그·유입·수요 — 각각 실패해도 리포트는 나간다."""
    lines = []
    try:
        from pipeline import site
        posts = site.collect_posts()
        lines.append(f"🌐 블로그 글 {len(posts)}개 (스폰서 {sum(1 for p in posts if p['draft'].get('sponsor'))})")
    except Exception as e:  # noqa: BLE001
        log.warning("블로그 집계 실패: %s", e)
    try:
        from pipeline import tracker
        if links:  # 채널·상위 링크 — 월요일에 따로 가던 링크 유입 리포트 (2026-11-17 합침)
            lines += [("🔗 " if i == 0 else "   ") + x for i, x in enumerate(tracker.weekly_message(*links).splitlines())]
        if tracker.configured():
            lines += tracker.waitlist_lines(7)  # 대기 명단 가입 수 (숫자만)
    except Exception as e:  # noqa: BLE001
        log.warning("유입 집계 실패: %s", e)
    try:
        from pipeline import affiliates
        lines += affiliates.report_lines(7)  # 올리브영 구매 링크 클릭 + 판매 상태 점검 (주 1회, 여기서 실행)
    except Exception as e:  # noqa: BLE001
        log.warning("구매 링크 집계 실패: %s", e)
    try:
        from pipeline import social
        if social.active():  # 2026-12-01 Threads 종료 (text_social.until)
            lines += social.reaction_lines(7)  # Threads·X 반응 수
            lines += social.experiment_lines()  # 공유 실험 글 vs 기존 글
    except Exception as e:  # noqa: BLE001
        log.warning("SNS 반응 집계 실패: %s", e)
    try:
        from pipeline import reddit
        lines += reddit.report_lines(7)  # Reddit 게시·반응·삭제·정지 (docs/reddit-ops.md)
    except Exception as e:  # noqa: BLE001
        log.warning("Reddit 집계 실패: %s", e)
    try:
        from pipeline import mentions
        lines += mentions.report_lines(7)  # 외부 언급 장부
    except Exception as e:  # noqa: BLE001
        log.warning("외부 언급 집계 실패: %s", e)
    try:
        from pipeline import trend
        lines += trend.report(data=trend_data)  # 글별 지난주 대비·새 글 첫 7일·그래프
    except Exception as e:  # noqa: BLE001
        log.warning("글 추세 집계 실패: %s", e)
    try:
        from pipeline import search_console
        lines += search_console.report_lines(7)  # 구글·Bing 노출·클릭·검색어·색인
    except Exception as e:  # noqa: BLE001
        log.warning("검색 현황 실패: %s", e)
    try:
        from pipeline import ai_traffic
        lines += ai_traffic.report_lines(7)  # AI 답변에서 온 방문·AI 봇이 읽어 간 글
    except Exception as e:  # noqa: BLE001
        log.warning("AI 유입 집계 실패: %s", e)
    try:
        from pipeline import demand
        tables = demand.all_scores()
        for name, label in (("procedures", "시술"), ("attractions", "관광지")):
            top = sorted((s for pid, s in tables[name].items() if pid != "other"), key=lambda s: -s["score"])[:3]
            lines.append(f"📈 수요 상위 {label}: " + ", ".join(s["name"] for s in top))
    except Exception as e:  # noqa: BLE001
        log.warning("수요 집계 실패: %s", e)
    return lines


def message(data: dict, extra: list[str]) -> str:
    g, m, w = data["grades"], data["moves"], data["waiting"]
    grades = " ".join(f"{GRADE_ICON[k]}{g[k]}" for k in GRADE_ICON if g[k]) or "-"
    posts = ", ".join(f"{ch} {n}" for ch, n in sorted(data["posts"].items())) or "0"
    agree, total = data["agreement"]
    lines = [f"[주간 리포트 상세 {iso_week()} · 지난 {data['days']}일]",
             f"✍️ 초안 {data['created']}건 (자동 검수 {grades}) · 수정 요청 {data['revisions']}",
             f"👍 승인 {m['approved']} · 폐기 {m['rejected']} · 🎬 렌더링 {m['rendered']} · 게시 OK {m['ready_to_publish']}",
             f"📤 게시 {posts} · 모든 채널 완료 {m['published']}",
             f"⏳ 대기: 검수 {w['drafts']} · 영상 확인 {w['rendered']} · 게시 키트 {w['ready_to_publish']}"]
    if total:
        lines.append(f"🤝 자동 검수-사람 판단 일치 {agree}/{total} ({round(agree * 100 / total)}%)")
    return "\n".join(lines + extra)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주간 리포트")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--detail", action="store_true", help="가장 최근 리포트의 상세를 출력")
    args = parser.parse_args(argv)
    if args.detail:
        print(detail_text())
        return 0
    checks = trust_check()  # 4주마다 — 사람이 정할 일이라 요약에 넣는다
    cited = []
    if checks:  # 4주 점검 주에는 AI 인용 점검도 같이 (Gemini 검색, 질문 20개)
        try:
            from pipeline import citation_check
            cited = citation_check.report_lines(citation_check.check())
        except Exception as e:  # noqa: BLE001
            log.warning("AI 인용 점검 실패: %s", e)
    trend_data = None
    try:
        from pipeline import trend
        trend_data = trend.collect()
    except Exception as e:  # noqa: BLE001
        log.warning("글 추세 집계 실패: %s", e)
    links = link_stats()
    lines = extras(trend_data, links) + cited
    media = [x for x in lines if x.startswith("MEDIA:")]  # 첨부 줄은 메시지 끝에, 저장본에는 넣지 않는다
    data = collect(args.days)
    text = summary(data, with_history(headline(trend_data, links)), trend_data, checks)
    path = ROOT / "reports" / "weekly" / f"{iso_week()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n" + DETAIL_MARK + message(data, [x for x in lines if x not in media]) + "\n", encoding="utf-8")
    print("\n".join([text, *media]))
    return 0


if __name__ == "__main__":
    run_cli("07_report", main)
