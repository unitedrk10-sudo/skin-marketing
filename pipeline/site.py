"""블로그 정적 사이트 생성·배포 — 사람이 승인한 초안의 블로그 글을 AI·검색이 읽기 좋은 사이트로 만든다.

게시 대상: approved/ 이후 상태(approved, rendered, ready_to_publish, published)의 초안 — 사람 검수를 통과한 글만.
(06_publish 의 ready_to_publish/ 제약은 영상 게시에 적용. 블로그는 텍스트라 초안 승인 = 게시 승인.)

    python -m pipeline.site build     # site/dist 생성
    python -m pipeline.site deploy    # build 후 바뀐 게 있으면 Cloudflare Workers(정적 자산)에 배포 (.env CLOUDFLARE_API_TOKEN·ACCOUNT_ID)

AI·검색용: 글마다 JSON-LD(MedicalWebPage/Article + FAQPage + citation), 출처 목록, sitemap.xml, robots.txt(AI 크롤러 허용),
llms.txt, rss.xml. 스폰서 글: 광고 배지·표시, 병원 링크 rel="sponsored" + 추적 링크 자동 치환(TRACKER 설정 시).
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import importlib
import html
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlparse

import markdown

from pipeline import affiliates, clinic_contacts, clinics, naver_trends, og, site_images, site_links, sponsors, tracker
from pipeline.common import (PRACTICE_KIND, ROOT, content_dir, draft_dirs, get_logger, is_medical_fact, load_draft, load_json,
                             load_review, load_yaml, run_cli, save_json, slugify)

log = get_logger("site")

PUBLIC_STATES = ("approved", "rendered", "ready_to_publish", "published")
# 중립 글의 "병원 찾기" 안내 — 개별 병원 대신 정부 공식 명단. 클릭 수 = 병원을 찾으러 나간 독자 수 (영업 근거)
REGISTRY_URL = "https://www.medicalkorea.or.kr/en/registeredhospitals"
REGISTRY_AXES = {"procedure", "price_guide", "how_to", "procedure_travel", "travel_guide", "review_curation", "trend"}
REGISTRY_KEY = "_registry"
CLINIC_LIST_AXES = {"procedure_travel", "travel_guide"}  # 코스 주변 피부과 목록을 붙이는 글 (중립 여행 글만)
CLINIC_KEY = "_clinic"  # 주변 병원 목록의 병원별 사이트 링크 (tracked_links.json 키: _clinic:<draft_id>:<병원 id>)
CONTACT_KEY = "_contact"  # 등록 기관의 공식 채널 (키: _contact:<등록번호>:<채널 종류>, 2026-11-30 pipeline/clinic_contacts.py)
# shortcut: 처음 켤 때 등록 기관 수천 곳의 추적 링크를 한 빌드에 다 만들지 않는다 — 나머지는 다음 빌드에서 (그동안은 바로 연결)
CONTACT_LINKS_PER_BUILD = 200
CLINICS_PATH = "/clinics/"
POLICY_PATH = "/policies/"
POLICY_REVIEWED = "2026-12-23"  # 정책 페이지 문구를 고칠 때 같이 바꾼다 (화면에 "Last reviewed" 로 나온다)
FACT_REF = re.compile(r"\s?\[(F\d+)\]")
FAQ_HEADING = re.compile(r"^(##|###)\s+.*\b(FAQ|Frequently Asked Questions)\b", re.I | re.M)
SAFE_HREF = re.compile(r"^(https?://|/|#|mailto:)", re.I)


def dist_dir() -> Path:
    return Path(os.environ.get("SKIN_SITE_DIR", ROOT / "site" / "dist"))


def state_file() -> Path:
    return content_dir() / "site" / "state.json"


def config() -> dict:
    cfg = load_yaml("site.yaml")
    cfg["domain"] = (cfg.get("domain") or "").strip().removeprefix("https://").strip("/")
    return cfg


def base_url(cfg: dict) -> str:
    return f"https://{cfg['domain']}" if cfg["domain"] else ""


# ---------------- 글 모으기 ----------------

def published_at(path: Path, draft: dict) -> str:
    """승인 시각 (history.json 의 approved 이동) — 없으면 생성 시각."""
    history = path / "history.json"
    if history.exists():
        for event in load_json(history):
            if event.get("to") == "approved":
                return event["at"]
    return draft.get("created_at", "")


def collect_posts(include_scheduled: bool = False) -> list[dict]:
    """게시할 글. 게시 일정(site.yaml publish_schedule)이 있으면 게시일이 아직 안 된 글은 빠진다 (include_scheduled=True 면 포함)."""
    posts, used = [], set()
    for state in PUBLIC_STATES:
        for path in draft_dirs(state):
            draft = load_draft(path)
            blog = draft.get("blog") or {}
            if not blog.get("markdown"):
                continue
            slug = slugify(blog.get("slug") or blog.get("title") or draft["id"], 60)
            if slug in used:
                slug = f"{slug}-{hashlib.sha1(draft['id'].encode()).hexdigest()[:4]}"
            used.add(slug)
            posts.append({"draft": draft, "path": path, "slug": slug, "date": published_at(path, draft)})
    posts = apply_schedule(posts, include_scheduled)
    return sorted(posts, key=lambda p: p["date"], reverse=True)


# ---------------- 게시 일정 (월·수·금 등) ----------------

KST = timezone(timedelta(hours=9))  # 한국은 서머타임이 없다
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def publish_schedule() -> dict | None:
    """site.yaml publish_schedule: {days: [mon, wed, fri], hour: 7, slots: {mon: info, …}} — 하루 1편, 한국 시간. 없으면 승인 즉시 게시.
    slots (2026-11-10): 요일마다 글 유형(channels.yaml topic_quota 이름)을 고정한다 — 시술·여행·화장품 주 1편씩."""
    cfg = load_yaml("site.yaml").get("publish_schedule")
    if not cfg or not cfg.get("days"):
        return None
    days = [WEEKDAYS.index(d.lower()[:3]) for d in cfg["days"]]
    slots = {WEEKDAYS.index(d.lower()[:3]): str(g) for d, g in (cfg.get("slots") or {}).items()}
    starts = {WEEKDAYS.index(d.lower()[:3]): str(v) for d, v in (cfg.get("starts") or {}).items()}
    return {"days": days, "hour": int(cfg.get("hour", 7)), "slots": {d: g for d, g in slots.items() if d in days}, "starts": starts}


def is_publish_day(rule: dict, day) -> bool:
    """게시 요일이고, 새로 늘린 요일이면 시작일(site.yaml publish_schedule.starts) 이후 — 2026-11-26 화요일 칸은 12/7 주부터라
    그 전 화요일을 '빈 날'로 알리지 않는다."""
    return day.weekday() in rule["days"] and day.isoformat() >= (rule.get("starts") or {}).get(day.weekday(), "")


def slot_group(draft: dict) -> str | None:
    """글 유형 → topic_quota 이름 (스폰서·목록에 없는 유형은 None = 아무 요일)."""
    if draft.get("sponsor"):
        return None
    for name, g in (load_yaml("channels.yaml").get("topic_quota") or {}).items():
        if draft.get("content_type") in (g.get("axes") or []):
            return name
    return None


def schedule_file() -> Path:
    return content_dir() / "site" / "schedule.json"


def now_kst() -> datetime:
    return datetime.now(KST)


def apply_schedule(posts: list[dict], include_scheduled: bool = False) -> list[dict]:
    """승인 순서대로 다음 빈 게시일(하루 1편)을 배정해 content/site/schedule.json 에 고정한다.
    이미 배포된 글은 승인일로 기록만 하고 그대로 둔다. 게시일·시각이 지난 글만 돌려준다."""
    rule = publish_schedule()
    if not rule:
        return posts
    f = schedule_file()
    sched = load_json(f) if f.exists() else {}
    deployed = set(load_json(state_file()).get("slugs", [])) if state_file().exists() else set()
    now = now_kst()
    changed = False
    ids = {p["draft"]["id"] for p in posts}
    reopened = {p.name for p in draft_dirs("drafts")}  # 승인 뒤 고치려고 검수로 되돌린 글 — 다시 승인하면 같은 날
    for did in [d for d in sched if d not in ids and d not in reopened and sched[d]["date"] >= now.date().isoformat()]:
        sched.pop(did)  # 폐기된 글의 자리는 비운다
        changed = True
    taken = {v["date"] for v in sched.values()}
    for p in sorted(posts, key=lambda x: x["date"]):
        did = p["draft"]["id"]
        if did in sched:
            continue
        if p["slug"] in deployed:  # 일정 도입 전에 이미 게시된 글
            day = datetime.fromisoformat(p["date"]).astimezone(KST).date() if p["date"] else now.date()
            sched[did] = {"date": day.isoformat(), "at": p["date"]}
        else:
            day = now.date()
            group = slot_group(p["draft"])
            slots = rule.get("slots") or {}
            allowed = [d for d, g in slots.items() if g == group] or rule["days"]  # 정해진 요일이 없는 유형은 아무 게시 요일
            while day.weekday() not in allowed or not is_publish_day(rule, day) or day.isoformat() in taken:
                day += timedelta(days=1)
            at = datetime(day.year, day.month, day.day, rule["hour"], tzinfo=KST)
            sched[did] = {"date": day.isoformat(), "at": at.isoformat()}
        taken.add(sched[did]["date"])
        changed = True
    if changed:
        save_json(f, sched)
    out = []
    for p in posts:
        slot = sched[p["draft"]["id"]]
        live = p["slug"] in deployed or datetime.fromisoformat(slot["at"]) <= now
        if live or include_scheduled:
            out.append({**p, "date": slot["at"] or p["date"], "scheduled": not live})
    return out


REMIND_EVENING = 18  # 전날 이 시각(KST) 이후 — 내일 게시일이 비어 있으면 알린다


def reminder_file() -> Path:
    return content_dir() / "site" / "reminders.json"


def publish_reminder(now: datetime | None = None) -> str:
    """게시일(site.yaml 게시 요일)에 올라갈 글이 없으면 알린다 — 전날 18시 이후, 당일 9시 이후 각 한 번."""
    rule = publish_schedule()
    if not rule:
        return ""
    now = now or now_kst()
    approved = {p["draft"]["id"]: p for p in collect_posts(include_scheduled=True)}  # 게시일 배정도 여기서
    f = schedule_file()
    # 날짜 → 그날 올라갈 글 (되돌린 글의 자리는 빈 것으로)
    by_date = {v["date"]: approved[did] for did, v in (load_json(f) if f.exists() else {}).items() if did in approved}
    taken = set(by_date)
    due = []
    tomorrow = now.date() + timedelta(days=1)
    if now.hour >= REMIND_EVENING and is_publish_day(rule, tomorrow) and tomorrow.isoformat() not in taken:
        due.append(("내일", tomorrow))
    if now.hour >= 9 and is_publish_day(rule, now.date()) and now.date().isoformat() not in taken:
        due.append(("오늘", now.date()))
    sent = load_json(reminder_file()) if reminder_file().exists() else []
    weekend = weekend_check(now, rule, by_date, sent)
    due = [(label, day) for label, day in due if f"{day}:{label}" not in sent]
    if not due:
        if weekend:
            save_json(reminder_file(), sent[-60:])
        return weekend
    waiting = [p for p in draft_dirs("drafts") if (p / "draft.json").exists()]
    names = "월화수목금토일"
    lines = []
    for label, day in due:
        lines.append(f"⏰ {label}({day:%m/%d} {names[day.weekday()]}) 블로그에 올라갈 글이 없습니다 "
                     f"(게시일 {'·'.join(names[d] for d in rule['days'])} {rule['hour']:02d}:00).")
        sent.append(f"{day}:{label}")
    when = "내일 07:00 에" if due[0][0] == "내일" else "바로 (1시간 안에)"
    if waiting:
        lines.append(f"- 검수 대기 초안 {len(waiting)}건 — 승인하면 {when} 게시됩니다 (먼저 승인한 글부터).")
    else:
        lines.append("- 검수 대기 초안도 없습니다 — 이번 주 주제 후보에서 골라 주세요 (초안·자동 검수까지 보통 30분~1시간).")
    save_json(reminder_file(), sent[-60:])
    return "\n".join(([weekend, ""] if weekend else []) + lines)


WEEKEND_HOUR = 10  # 토·일 이 시각(KST) 이후 — 다음 주 현황


def _post_status(path: Path) -> tuple[str, str]:
    """(아이콘, 남은 지적 요약) — 자동 검수 결과 기준, 한국어 번역이 있으면 한국어."""
    human = importlib.import_module("pipeline.03_review")
    review = load_review(path) or {}
    issues = human._issues(review)
    if not issues:
        return human.GRADE_ICON.get(review.get("grade"), "❔"), ""
    ko = human._korean(path)
    first = ko["findings"][0] if ko and ko.get("findings") else issues[0]["message"]
    first = re.sub(r"^\[[^\]]*\]\s*", "", first).split(" → ")[0][:70]
    return human.GRADE_ICON.get(review.get("grade"), "❔"), f"지적 {len(issues)}건 남음 ({first})"


def weekend_check(now: datetime, rule: dict, by_date: dict[str, dict], sent: list[str]) -> str:
    """주말 검수용 다음 주 현황 (2026-10-11): 토 10시 이후 항상 — 날짜별 글·남은 지적·빈 날·검수 대기 초안.
    일 10시 이후에는 빈 날이나 검수 대기 초안이 남았을 때만 다시. sent 에 기록을 더한다."""
    if now.weekday() not in (5, 6) or now.hour < WEEKEND_HOUR or f"{now.date()}:weekend" in sent:
        return ""
    human = importlib.import_module("pipeline.03_review")
    monday = now.date() + timedelta(days=7 - now.weekday())
    days = [day for d in rule["days"] if is_publish_day(rule, day := monday + timedelta(days=d))]
    empty = [d for d in days if d.isoformat() not in by_date]
    waiting = [p for p in draft_dirs("drafts") if (p / "draft.json").exists()]
    sent.append(f"{now.date()}:weekend")
    if now.weekday() == 6 and not empty and not waiting:
        return ""  # 일요일: 남은 일이 없으면 조용히
    names = "월화수목금토일"
    lines = [f"📅 다음 주 블로그 현황 ({monday:%m/%d}~)" + (" — 아직 남은 일" if now.weekday() == 6 else "")]
    check = []
    for d in days:
        post = by_date.get(d.isoformat())
        if not post:
            lines.append(f"{names[d.weekday()]} ❌ 비어 있음")
            continue
        icon, note = _post_status(post["path"])
        c = human.code(post["draft"]["id"])
        lines.append(f"{names[d.weekday()]} ✅ [{c}] {post['draft']['blog'].get('title', '')} {icon}" + (f" — {note}" if note else ""))
        if note:
            check.append(f"{c}(⚠️ 승인됨, 보강하려면 `{c} 되돌리기: …`)")
    for p in waiting:
        icon, note = _post_status(p)
        c = human.code(p.name)
        lines.append(f"🕓 검수 대기 [{c}] {load_draft(p)['blog'].get('title', '')} {icon}" + (f" — {note}" if note else ""))
        check.append(f"{c}(검수 대기 → 승인하면 빈 날부터 배정)")
    if empty and not waiting:
        check.append(f"빈 날 {len(empty)}개 — 주제 후보에서 골라 주세요 (초안·자동 검수까지 보통 30분~1시간)")
    lines.append("🔎 검토 필요: " + (" · ".join(check) if check else "없음 — 다음 주 준비 완료"))
    return "\n".join(lines)


def content_log_file() -> Path:
    return content_dir() / "site" / "content_log.json"


def track_modified(posts: list[dict], now: datetime | None = None) -> list[str]:
    """글 내용(본문·사실)이 처음 게시 뒤 바뀌면 수정 시각을 기록한다 → post["modified"]. 반환: 이번에 바뀐 글의 slug."""
    f = content_log_file()
    log_ = load_json(f) if f.exists() else {}
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    changed = []
    for p in posts:
        blog, did = p["draft"]["blog"], p["draft"]["id"]
        digest = hashlib.sha256(json.dumps([blog.get("title"), blog.get("markdown"), p["draft"].get("facts", [])],
                                           ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        entry = log_.get(did)
        if entry is None:
            log_[did] = {"hash": digest, "updated_at": ""}
        elif entry["hash"] != digest:
            log_[did] = {"hash": digest, "updated_at": stamp}
            changed.append(p["slug"])
        updated = log_[did]["updated_at"]
        p["modified"] = updated if updated and updated > p["date"] else p["date"]
    save_json(f, log_)
    return changed


def schedule_message() -> str:
    """텔레그램용: 게시 예정 글과 날짜."""
    upcoming = sorted((p for p in collect_posts(include_scheduled=True) if p.get("scheduled")), key=lambda p: p["date"])
    if not upcoming:
        return "게시 예정 글 없음" + ("" if publish_schedule() else " (게시 일정 없음 — 승인 즉시 게시)")
    names = "월화수목금토일"
    lines = ["[블로그 게시 예정]"]
    for p in upcoming:
        at = datetime.fromisoformat(p["date"]).astimezone(KST)
        lines.append(f"- {at:%m/%d}({names[at.weekday()]}) {at:%H:%M} {p['draft']['blog'].get('title', '')}")
    return "\n".join(lines)


# ---------------- 본문 변환 ----------------

SENTENCE_END = re.compile(r"[.!?][\"'”’)\]]*\s")


def collapse_refs(md: str, facts: list[dict]) -> str:
    """같은 출처의 [F#] 가 바로 붙어 있거나 이어지는 문장마다 거듭 붙으면 마지막 하나만 남긴다 — 화면용
    (2026-12-23: 같은 [1] 이 한 글에 34번, "[1] [1]" 이 나란히). 한 줄(문단·목록 한 줄) 안에서만 묶고, 두 번호 사이에
    출처 없는 문장이 끼어 있으면 그대로 둔다 — 그 문장이 그 출처의 말로 읽히지 않게. 표 줄은 칸마다 출처라 건드리지 않는다."""
    key = {f["id"]: ("clinic" if f.get("kind") == PRACTICE_KIND else f.get("url")) for f in facts}
    out = []
    for line in md.split("\n"):
        refs = [m for m in FACT_REF.finditer(line) if key.get(m.group(1))]
        drop = [a for a, b in zip(refs, refs[1:]) if not line.lstrip().startswith("|")
                and key[a.group(1)] == key[b.group(1)]
                and not SENTENCE_END.search(line[a.end():b.start()].lstrip(" .,;:!?\"'”’)"))]
        for m in reversed(drop):
            line = line[:m.start()] + line[m.end():]
        out.append(line)
    return "\n".join(out)


def _numbered_sources(md: str, facts: list[dict]) -> tuple[str, list[dict]]:
    """[F#] → 출처 번호. 같은 URL 은 한 번호로 묶는다. 의료 정보는 번호가 출처 페이지로 바로 연결된다 (출처 도메인 표시)."""
    md = collapse_refs(md, facts)
    by_id = {f["id"]: f for f in facts}
    sources: list[dict] = []
    number_of_url: dict[str, int] = {}

    def repl(m: re.Match) -> str:
        fact = by_id.get(m.group(1))
        if not fact:
            return ""
        if fact.get("kind") == PRACTICE_KIND:  # 여러 병원 공통 정보 — 특정 병원을 링크·출처 목록에 올리지 않는다
            return ('<sup class="ref" title="Based on what several Seoul clinic websites describe in common">'
                    '[clinic websites]</sup>')
        if fact["url"] not in number_of_url:
            sources.append({"url": fact["url"], "title": fact.get("source_title") or hostname(fact["url"])})
            number_of_url[fact["url"]] = len(sources)
        n = number_of_url[fact["url"]]
        if not is_medical_fact(fact):  # 여행 정보는 글 아래 출처 목록으로
            return f'<sup class="ref"><a href="#src-{n}">[{n}]</a></sup>'
        url = html.escape(fact["url"], quote=True)
        title = html.escape(f"Source: {fact.get('source_title') or hostname(fact['url'])}", quote=True)
        # rel·target 은 _rewrite_links 가 붙인다 (스폰서 병원 사이트면 rel=sponsored)
        return f'<sup class="ref"><a href="{url}" title="{title}">[{n} · {html.escape(hostname(fact["url"]))}]</a></sup>'

    # 원시 HTML 차단 (LLM 출력·출처 텍스트로 스크립트가 들어오지 않게) — 인용(>)은 유지
    safe = autolink(md.replace("<", "&lt;"))
    # 표 칸 안의 [F#] 도 있으니 출처 제목·주소의 | 가 표를 깨지 않게 (2026-11-07 비교표)
    return FACT_REF.sub(lambda m: repl(m).replace("|", "&#124;"), safe), sources


BARE_URL = re.compile(r"(?<![(\[<\"'=])\bhttps?://[^\s)\]<>\"']+")


def autolink(md: str) -> str:
    """본문에 그냥 적힌 URL 을 마크다운 링크로 (이미 [text](url) 인 것은 그대로)."""
    def repl(m: re.Match) -> str:
        url = m.group(0).rstrip(".,;:!?")
        return f"[{url}]({url})" + m.group(0)[len(url):]
    return BARE_URL.sub(repl, md)


def hostname(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _rewrite_links(body: str, sponsor: dict | None, tracked_url: str | None) -> str:
    """안전하지 않은 href 제거, 외부 링크 새 창·noopener, 스폰서 병원 링크는 rel=sponsored (+추적 링크)."""
    official = sponsors.official_host(sponsor) if sponsor else None

    def repl(m: re.Match) -> str:
        href = html.unescape(m.group(1))
        if not SAFE_HREF.match(href):
            return 'href="#"'
        if href.startswith("http"):
            host = hostname(href)
            if official and (host == official or host.endswith("." + official)):
                target = tracked_url or href
                return f'href="{html.escape(target)}" rel="sponsored noopener" target="_blank"'
            return f'href="{html.escape(href)}" rel="noopener" target="_blank"'
        return m.group(0)

    return re.sub(r'href="([^"]*)"', repl, body)


def render_markdown(md: str) -> str:
    out = markdown.markdown(md, extensions=["extra", "sane_lists", "toc"], output_format="html")
    # 표는 가로 스크롤 상자 안에 — 휴대폰에서 넓은 표가 글 전체를 화면 밖으로 밀었다 (2026-12-07)
    return out.replace("<table>", '<div class="tscroll"><table>').replace("</table>", "</table></div>")


def strip_leading_h1(md: str) -> str:
    """제목은 페이지 H1 으로 따로 넣으므로 본문의 첫 H1 을 뺀다 (스폰서 글은 광고 표시 뒤에 H1 이 온다)."""
    return re.sub(r"^#\s+[^\n]*\n?", "", md, count=1, flags=re.M)


def extract_faq(md: str) -> list[dict]:
    m = FAQ_HEADING.search(md)
    if not m:
        return []
    section = md[m.end():]
    level = len(m.group(1))  # ### FAQ 이면 다음 ##·### 소제목에서 끝
    nxt = re.search(r"^##\s" if level == 2 else r"^#{2,3}\s", section, re.M)
    section = section[: nxt.start()] if nxt else section
    faq = []
    # 질문은 ### 소제목 또는 굵은 글씨 한 줄(**질문?**, 2026-11-07 — 글 14편 중 10편이 이 형식이라 FAQPage 가 빠져 있었다)
    pattern = r"^###\s+(.+?)\s*$\n(.*?)(?=^###\s|\Z)"
    if not re.search(r"^###\s", section, re.M):
        pattern = r"^\*\*(.+?\?)\*\*[ \t]*\n?(.*?)(?=^\*\*.+?\?\*\*|\Z)"
    for q in re.finditer(pattern, section, re.M | re.S):
        answer = re.sub(r"\s+", " ", FACT_REF.sub("", q.group(2))).strip()
        answer = re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"[*_`>]", "", answer))  # [F#] 뺀 자리의 " ." 정리
        if answer:
            faq.append({"q": q.group(1).strip().rstrip("?") + "?", "a": answer})
    return faq


# ---------------- HTML ----------------

# 디자인 A "Clean clinic" (2026-10-10 시안 선택): 오프화이트·세이지 그린, 제목 Instrument Serif(우리 사이트에서 직접 제공 —
# 외부 글꼴 서버는 방문자 정보 전송이라 쓰지 않는다, 파일이 없으면 기기 세리프체), 본문 Inter/기기 산세리프, 넓은 여백.
CSS = """
@font-face{font-family:"Instrument Serif";src:url(/fonts/InstrumentSerif-Regular.woff2) format("woff2");font-display:swap}
@font-face{font-family:"Instrument Serif";font-style:italic;src:url(/fonts/InstrumentSerif-Italic.woff2) format("woff2");font-display:swap}
:root{--bg:#FBF9F6;--surface:#fff;--ink:#1B1F1D;--muted:#6B716E;--line:#E9E3DA;--sage:#5E7A6B;--sage-soft:#EEF2EF;--sand:#F1EBE2;
--deep:#1E2A25;--accent:#713D49;--accent-soft:#F3E8EA;--ad:#8a5a00;--adbg:#fff6e0;
--serif:"Instrument Serif","Iowan Old Style","Palatino Linotype",Palatino,Georgia,serif;
--sans:Inter,system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.65 var(--sans);-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}img{display:block;max-width:100%}
.wrap{max-width:1240px;margin:0 auto;padding:0 40px}
.kicker{font-size:12px;letter-spacing:.18em;text-transform:uppercase;color:var(--sage);font-weight:500;margin:0}
.cat{font-size:11.5px;letter-spacing:.16em;text-transform:uppercase;color:var(--sage);font-weight:600}
.meta{font-size:13px;color:var(--muted)}
.badge{display:inline-block;background:var(--adbg);color:var(--ad);border:1px solid var(--ad);border-radius:5px;padding:0 7px;
font-size:12px;font-weight:700;letter-spacing:0;text-transform:none}
.hd{border-bottom:1px solid var(--line);background:var(--bg)}.hd-in{display:flex;align-items:center;height:84px}
/* 팔레트 '차콜' (site.yaml palette: charcoal) — 차콜·아이보리·토프, 포인트 버건디는 같다 */
html[data-palette=charcoal]{--bg:#F8F6F1;--ink:#1A1A1A;--muted:#6E6A64;--line:#E6E0D6;--sage:#7D7062;--sage-soft:#F0ECE6;
--sand:#EFE9E1;--deep:#1F1F1F}
.brand{margin-right:auto;display:flex;align-items:center;line-height:1}
/* 로고 묶음 비율 (2026-10-10 확정, 워드마크 글자 크기 F 기준): 심볼 1.63F · KOREA 0.32F(자간 .52em) · 간격 0.47F.
   머리말 F=30px → 심볼 49px. 꼬리말·링크 미리보기 카드(og.lockup)도 같은 비율 */
.brand img{width:49px;height:49px;border-radius:22%;margin-right:14px}
.wm{display:inline-flex;flex-direction:column;align-items:center}
.wm b{font-family:var(--serif);font-weight:400;font-size:30px;letter-spacing:-.01em;line-height:26px;display:block}
.wm small{font-family:var(--sans);font-size:9.5px;line-height:10px;letter-spacing:.52em;margin-right:-.52em;margin-top:2px;font-weight:500;color:var(--muted);display:block}
.hd nav a{font-size:12px;letter-spacing:.16em;text-transform:uppercase;color:#4c524f;margin-left:34px}.hd nav a:hover{color:var(--sage)}
.hero{display:grid;grid-template-columns:5fr 6fr;gap:72px;align-items:stretch;padding:64px 0 24px}
.hero h1{font-family:var(--serif);font-weight:400;font-size:78px;line-height:1;letter-spacing:-.015em;margin:22px 0 26px}
.hero h1 em{color:var(--sage)}
.hero .sub{font-size:19px;line-height:1.6;color:#565c59;max-width:30em;margin:0 0 34px}
.aff-top{font-size:14px;color:var(--muted);border-left:3px solid var(--line);padding:2px 0 2px 12px;margin:14px 0 0}
.buy{border:1px solid var(--line);background:var(--surface);border-radius:3px;padding:22px 26px;margin:40px 0}.buy h2{margin-top:0}
.buy .aff-note{font-size:14px;margin:0 0 12px}.buy ul{margin:0 0 12px;padding-left:20px}.buy li{margin:6px 0}
.wl{border:1px solid var(--line);background:var(--surface);border-radius:3px;padding:28px 30px;margin:44px 0}
.wl .wl-h{display:block;font-family:var(--serif);font-size:30px;line-height:1.15;margin:8px 0 10px}.wl p{margin:0 0 14px;font-size:16px;line-height:1.6}
.wl form{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:16px 0 10px}
.wl input[type=email],.wl select{font:inherit;font-size:16px;padding:13px 14px;border:1px solid var(--line);border-radius:3px;background:var(--bg);color:var(--ink);min-width:0;height:50px;box-sizing:border-box}
.wl input[type=email]{flex:1 1 220px}.wl select{flex:1 1 180px}.wl .ck{flex:1 1 100%;font-size:14px;color:var(--muted)}.wl .ck a{color:var(--sage);text-decoration:underline}
.wl button{border:0;cursor:pointer;font-family:inherit}.wl .hp{position:absolute;left:-9999px;width:1px;height:1px;opacity:0}
.wl .err{color:var(--accent);font-weight:500}
.btn{display:inline-block;background:var(--accent);color:#fff;padding:15px 28px;border-radius:999px;font-size:15px;font-weight:500}
.tlink{margin-left:22px;font-size:15px;border-bottom:1px solid currentColor;padding-bottom:2px}
.hero-img{margin:0;position:relative;min-height:420px}.hero-img img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:35% 50%;border-radius:3px}
.proof{display:grid;grid-template-columns:repeat(3,1fr);border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.proof div{padding:30px 34px 30px 0}.proof div+div{padding-left:34px;border-left:1px solid var(--line)}
.proof b{display:block;font-family:var(--serif);font-weight:400;font-size:52px;line-height:1;margin-bottom:10px}
.proof span{font-size:14px;color:var(--muted)}
.sec{margin-top:84px}.sec-hd{display:flex;align-items:baseline;justify-content:space-between;margin-bottom:30px}
.sec-hd h2{font-family:var(--serif);font-weight:400;font-size:46px;margin:0;letter-spacing:-.01em}
.sec-hd span{font-size:14px;color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:12px}
.chip{border:1px solid var(--line);border-radius:999px;padding:12px 22px;font-size:15px;background:var(--surface)}
.chip small{color:var(--muted);margin-left:8px;font-size:12px}a.chip:hover{border-color:var(--sage);color:var(--sage)}
.feat{display:grid;grid-template-columns:7fr 5fr;gap:56px;align-items:center;margin-bottom:64px}
.feat h3{font-family:var(--serif);font-weight:400;font-size:44px;line-height:1.05;margin:14px 0 16px}
.feat p{color:var(--muted);font-size:17px;margin:0 0 18px}
.ph{aspect-ratio:3/2;border-radius:3px;overflow:hidden;background:linear-gradient(135deg,var(--sand),var(--sage-soft))}
.ph img{width:100%;height:100%;object-fit:cover;filter:saturate(.85)}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:44px 32px;list-style:none;margin:0;padding:0}
.card .ph{aspect-ratio:4/3;margin-bottom:18px}
.card h3{font-family:var(--serif);font-weight:400;font-size:27px;line-height:1.12;margin:10px 0 10px}
.card p{color:var(--muted);font-size:15px;margin:0 0 12px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.band{background:var(--sand);margin-top:96px}.band-in{display:grid;grid-template-columns:1fr 1fr;gap:72px;padding-top:84px;padding-bottom:84px}
.band h2{font-family:var(--serif);font-weight:400;font-size:50px;line-height:1.05;margin:16px 0 18px}
.band p{color:#5a605d;font-size:17px;margin:0}.band .kicker{font-size:12px;color:var(--sage)}
.band ol{list-style:none;margin:2px 0 0;padding:0;border-top:1px solid #DCD3C6}
.band li a{border-bottom:1px solid #DCD3C6;padding:22px 0;display:flex;justify-content:space-between;gap:20px;font-size:18px}
.band li a span{color:var(--sage)}
.ft{background:var(--deep);color:#C9D3CE;margin-top:96px}main:has(> .band:last-child)+.ft{margin-top:0}.ft-in{display:grid;grid-template-columns:2fr 1fr 1fr;gap:48px;padding-top:64px;padding-bottom:64px}
.ft .brand{color:#F4F1EC;display:inline-flex;margin-bottom:16px}.ft .wm small{color:#A9B3AE}.ft p{font-size:14px;margin:0;max-width:34em}
.ft h4{font-size:12px;letter-spacing:.16em;text-transform:uppercase;color:#8FA399;margin:6px 0 14px;font-weight:600}
.ft a{display:block;font-size:14px;margin:6px 0}.ft a:hover{color:#fff}
/* 글 화면 */
.crumbs{font-size:13px;color:var(--muted);padding-top:34px}.crumbs a{border-bottom:1px solid var(--line)}
.art-hd{padding-top:22px}
.art-hd h1{font-family:var(--serif);font-weight:400;font-size:66px;line-height:1.02;letter-spacing:-.015em;margin:16px 0 18px;max-width:15em}
.art-hd .sub{font-size:20px;color:#565c59;max-width:36em;margin:0 0 24px}
.ameta{display:flex;flex-wrap:wrap;gap:10px 26px;font-size:13.5px;color:var(--muted)}.ameta .ok{color:var(--sage);font-weight:600}
.art-img{margin:0 auto;padding-top:34px}.art-img img{width:100%;height:auto;aspect-ratio:21/8;object-fit:cover;object-position:50% 30%;border-radius:3px;
filter:saturate(.85)}
.art-img figcaption{font-size:12px;color:var(--muted);text-align:right;margin-top:8px}.art-img figcaption a{border-bottom:1px solid var(--line)}
.art-grid{display:grid;grid-template-columns:250px minmax(0,700px);gap:80px;padding-top:56px;justify-content:center}
.side{position:sticky;top:28px;align-self:start;font-size:14px;padding-top:27px}
.label{font-size:11.5px;letter-spacing:.16em;text-transform:uppercase;color:var(--muted);font-weight:600;margin:0 0 12px}
.side ol{padding:0;margin:0 0 30px;list-style:none;border-left:1px solid var(--line)}
a.how{font-size:13px;color:var(--sage);text-decoration:underline;text-underline-offset:3px;white-space:nowrap}
.toc summary{list-style:none;cursor:pointer}.toc summary::-webkit-details-marker{display:none}
.revised{font-size:12px;color:var(--muted);margin:28px 0 0}
.short{background:var(--sand);border-radius:4px;padding:22px 26px;margin:0 0 32px}.short .label{margin-bottom:8px}.short p:last-child{margin-bottom:0}
.side li a{display:block;padding:7px 0 7px 16px;color:#4c524f}.side li a:hover{color:var(--ink)}
.doc{background:var(--sand);border-radius:4px;padding:16px 18px;font-size:13.5px;color:#5a605d}.doc b{color:var(--ink)}
.glance{background:var(--surface);border:1px solid var(--line);border-radius:4px;padding:26px 30px;margin-bottom:40px}
.glance dl{margin:0;display:grid;grid-template-columns:150px 1fr;gap:14px 24px;font-size:15.5px}
.glance dt{color:var(--muted);font-size:13px;letter-spacing:.04em;padding-top:2px}.glance dd{margin:0}
.trend{border-left:3px solid var(--sage);background:var(--sage-soft);padding:16px 20px;margin:0 0 36px;font-size:15px}
.trend .label{margin-bottom:8px}.trend ul{margin:0 0 8px;padding-left:18px}.trend li{margin:2px 0}
.trend .note{margin:0;font-size:13px;color:var(--muted)}.trend .note a{color:var(--sage);text-decoration:underline}
.page.trends{max-width:1040px}.tscroll{overflow-x:auto}.trends td.num{text-align:right;white-space:nowrap}
.trends td.tg{font-size:14px;min-width:220px}.spark{color:var(--sage);display:block}.trends [lang=ko]{word-break:keep-all}.trends .ml{display:none}
.trends ol.rg{margin:0;padding-left:1.4em}.trends ol.rg li{margin:0 0 4px}.trends a.all{display:block;margin-top:4px}
@media (max-width:640px){.trends thead{display:none}.trends table,.trends tbody{display:block}.trends tr{display:grid;grid-template-columns:2em 1fr auto;column-gap:10px;row-gap:4px;padding:14px 0;border-bottom:1px solid var(--line)}.trends td{border:0;padding:0}.trends td:nth-child(1){grid-row:1/span 4;text-align:left}.trends td:nth-child(2){grid-column:2}.trends td:nth-child(3){grid-column:3;grid-row:1}.trends td:nth-child(4){grid-column:2/4;text-align:left}.trends td:nth-child(5){grid-column:2/4}.trends td.tg{grid-column:2/4;min-width:0}.trends .ml{display:inline;color:var(--muted)}.trends td.tg .ml{display:block}}
.prose{font-size:17.5px;line-height:1.78;overflow-wrap:break-word}.prose .tscroll{margin:0 0 1.15em}.prose p{margin:0 0 1.15em}
.prose h2{font-family:var(--serif);font-weight:400;font-size:38px;line-height:1.1;margin:1.6em 0 .5em;letter-spacing:-.01em;scroll-margin-top:24px}
.prose h3{font-size:19px;margin:1.4em 0 .4em}.prose ul,.prose ol{padding-left:1.2em}.prose li{margin:.35em 0}
.prose a{color:var(--accent);text-decoration:underline;text-decoration-color:#D9BFC5;text-underline-offset:3px}
.prose blockquote{margin:1.2em 0;padding:.8em 1.1em;border-left:3px solid var(--sage);background:var(--sage-soft)}
sup.ref a,.glance .ref{font-size:11px;font-weight:500;color:var(--sage);background:var(--sage-soft);border-radius:3px;padding:1px 5px;
margin-left:3px;text-decoration:none;white-space:nowrap}
.prose .box{margin:1.6em 0;padding:1em 1.3em;border:1px solid var(--line);border-radius:4px;background:var(--surface);font-size:16px}
.prose .box h2{font-size:28px;margin:.2em 0 .5em}.clinics ol{font-size:15px;padding-left:1.4em}
.adcard{margin:1.2em 0;padding:.7em 1em;border:1px dashed var(--line);border-radius:4px;font-size:15px;background:var(--surface)}
.reg{display:inline-block;border:1px solid var(--line);border-radius:5px;padding:0 7px;font-size:12px;color:var(--muted)}
.contacts{margin:.15em 0 .5em;font-size:14px}.cfilter{display:flex;gap:16px;flex-wrap:wrap;margin:1em 0}
/* 채널 종류 표시 (2026-12-08) — 글자 이름 앞에 작은 색 칸. 그림 파일 없이 CSS 로만 (목록 한 쪽에 2천 줄) */
.contacts a[data-i]::before{content:attr(data-i);display:inline-block;width:17px;height:17px;margin-right:4px;
border-radius:4px;font:700 11px/17px system-ui,sans-serif;text-align:center;vertical-align:-3px;color:var(--bg);background:var(--ink)}
.contacts a[data-i="K"]::before{background:#fee500;color:#3c1e1e}    /* 카카오톡 */
.contacts a[data-i="L"]::before{background:#06c755;color:#fff}       /* LINE */
.contacts a[data-i="W"]::before{background:#25d366;color:#fff}       /* WhatsApp */
.contacts a[data-i="我"]::before{background:#07c160;color:#fff;font-size:10px}  /* WeChat */
.contacts a[data-i="N"]::before{background:#03c75a;color:#fff}       /* 네이버 예약 */
.contacts a[data-i="I"]::before{background:#e1306c;color:#fff}       /* 인스타그램 */
/* 브랜드가 없는 것(예약 페이지·양식·전화·이메일)은 칸 없이 기호만 */
.contacts a[data-i="📅"]::before,.contacts a[data-i="✉"]::before,.contacts a[data-i="☎"]::before{
background:none;color:inherit;width:auto;font-size:13px;vertical-align:baseline}
.cfilter select{font:inherit;padding:4px 8px;max-width:100%}.az{display:flex;flex-wrap:wrap;gap:4px;width:100%}
.az button{font:inherit;font-size:14px;min-width:36px;min-height:36px;padding:2px 6px;border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:4px;cursor:pointer}
.az button[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}.clist{padding-left:1.4em}.clist li{margin:.7em 0}
.sources{border-top:1px solid var(--line);margin-top:48px;padding-top:8px;font-size:15px}
.sources h2{font-size:30px}.sources li{margin:.5em 0;word-break:break-word}.sources a{color:var(--ink)}
/* 이어서 읽기 (2026-11-10, pipeline/site_links.py) — 사이트 안 글 링크만 */
.related{border-top:1px solid var(--line);margin-top:48px;padding-top:8px}.related h2{font-size:30px}
.related h3{font-size:12px;letter-spacing:.16em;text-transform:uppercase;color:var(--muted);font-weight:600;margin:1.4em 0 .4em}
.related ul{list-style:none;padding:0;margin:0}.related li{margin:0}
.prose .related li a{display:block;padding:12px 0;border-bottom:1px solid var(--line);color:var(--ink);text-decoration:none;font-size:17px;line-height:1.4}
.prose .related li a:hover{color:var(--accent)}.related .cat{display:block;margin-bottom:3px}
.prose .related .chip{text-decoration:none;color:var(--ink);font-size:14px;padding:8px 16px}
.tlist{list-style:none;margin:40px 0 0;padding:0;border-top:1px solid var(--line);max-width:760px}
.tlist li a{border-bottom:1px solid var(--line);padding:20px 0;display:flex;justify-content:space-between;gap:20px;font-size:19px}
.tlist li a span{color:var(--muted);font-size:14px}.tlist li a:hover{color:var(--sage)}
.stype{display:inline-block;font-size:11px;font-weight:600;border-radius:3px;padding:1px 7px;margin-left:6px;background:var(--sage-soft);color:var(--sage)}
.page{max-width:720px;margin:56px auto 0;padding:0 24px;font-size:17px;line-height:1.75}
.page h1{font-family:var(--serif);font-weight:400;font-size:56px;line-height:1.05;margin:0 0 20px}
.page h2{font-family:var(--serif);font-weight:400;font-size:32px;margin:1.6em 0 .4em}.page a{color:var(--sage)}
table{border-collapse:collapse;width:100%;font-size:15px}td,th{border:1px solid var(--line);padding:6px 10px;text-align:left}
/* 한국어 페이지(병원 안내): Instrument Serif 에 한글이 없어 제목도 한글 고딕으로 */
html:lang(ko) .page{font-family:"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",var(--sans);word-break:keep-all}
html:lang(ko) .page h1,html:lang(ko) .page h2{font-family:inherit;font-weight:700;letter-spacing:-.02em}
html:lang(ko) .page h1{font-size:44px;line-height:1.25}html:lang(ko) .page h2{font-size:24px}
@media (max-width:900px){.hd-in{flex-wrap:wrap;height:auto;padding-top:16px}.hd nav{display:flex;gap:22px;width:100%;overflow-x:auto;white-space:nowrap;padding:12px 0 14px;scrollbar-width:none}.hd nav a{margin-left:0}}
@media (max-width:760px){.wrap{padding-left:20px;padding-right:20px}.hero-img{min-height:0;aspect-ratio:6/5}.side{padding-top:0}.hero{grid-template-columns:1fr;gap:28px;padding:32px 0 44px}
.hero h1{font-size:48px}.hero-img{order:-1}.proof{grid-template-columns:1fr}.proof div{padding:20px 0!important;border-left:0!important}
.proof div+div{border-top:1px solid var(--line)}.sec{margin-top:56px}.sec-hd{gap:16px}.sec-hd h2{font-size:34px;line-height:1.1}.sec-hd a{white-space:nowrap}
.feat,.grid,.band-in,.ft-in{grid-template-columns:1fr;gap:28px}.feat h3{font-size:34px}.band-in{padding-top:56px;padding-bottom:56px}
.art-fig{margin:28px 0}.art-fig img{width:100%;height:auto;border-radius:18px;display:block}.art-fig figcaption{font-size:14px;color:#5b6b62;margin-top:8px}.band h2{font-size:36px}.art-hd h1{font-size:42px}.art-grid{grid-template-columns:minmax(0,1fr);gap:20px;padding-top:32px}.prose .tscroll th,.prose .tscroll td{min-width:9em}.side{position:static}
.glance{padding:20px}.glance dl{grid-template-columns:1fr;gap:4px}.glance dt{margin-top:10px}.art-img img{aspect-ratio:4/3}.page h1{font-size:40px}
.side .toc{border:1px solid var(--line);border-radius:4px;padding:12px 16px;margin-bottom:12px;background:var(--surface)}
.side .toc summary{margin:0}.side .toc summary::after{content:" +"}.side .toc[open] summary::after{content:" −"}.side .toc ol{margin:12px 0 4px}
.short{padding:18px 20px}}
"""


def page(cfg: dict, title: str, body: str, *, path: str, description: str = "", jsonld: list[dict] | None = None,
         noindex: bool = False, image: str | None = None, lang: str | None = None) -> str:
    base = base_url(cfg)
    data_link = '<a href="/data/">Open data</a>' if cfg.get("data_page") else ""
    esc = html.escape
    image = image or ("/og/default.png" if cfg.get("_og_images") else None)
    head = [
        '<meta charset="utf-8">', '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{esc(title)}</title>", f'<meta name="description" content="{esc(description or cfg["description"])}">',
        f'<meta property="og:title" content="{esc(title)}">', f'<meta property="og:site_name" content="{esc(cfg["name"])}">',
        f'<meta property="og:description" content="{esc(description or cfg["description"])}">',
        f'<meta property="og:type" content="{"article" if path.count("/") == 2 and path not in ("/about/", "/privacy/", "/treatments/", "/partners/", "/data/", "/trends/", CLINICS_PATH, POLICY_PATH) else "website"}">',
        '<link rel="icon" href="/favicon.ico" sizes="48x48"><link rel="icon" href="/icon-192.png" type="image/png" sizes="192x192">'
        '<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="manifest" href="/site.webmanifest">'
        '<meta name="theme-color" content="#FBF9F6">',
        f'<link rel="alternate" type="application/rss+xml" title="{esc(cfg["name"])}" href="/rss.xml">',
        f"<style>{CSS}</style>",
    ]
    if image:  # 링크 미리보기 카드 (SNS·메신저·검색)
        src = f"{base}{image}" if base else image
        head += [f'<meta property="og:image" content="{esc(src)}">', '<meta property="og:image:width" content="1200">',
                 '<meta property="og:image:height" content="630">', '<meta name="twitter:card" content="summary_large_image">']
    if base:
        head.append(f'<meta property="og:url" content="{base}{path}">')
    if base:
        head.append(f'<link rel="canonical" href="{base}{path}">')
    if cfg.get("analytics_token"):  # Cloudflare Web Analytics — 쿠키 없음, 방문·유입 경로(AI 검색 포함) 집계
        beacon = html.escape(json.dumps({"token": cfg["analytics_token"]}))
        head.append(f'<script defer src="https://static.cloudflareinsights.com/beacon.min.js" data-cf-beacon="{beacon}"></script>')
    if noindex:
        head.append('<meta name="robots" content="noindex">')
    for data in jsonld or []:
        head.append('<script type="application/ld+json">' + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + "</script>")
    contact = f'<a href="mailto:{esc(cfg["contact_email"])}">{esc(cfg["contact_email"])}</a>' if cfg.get("contact_email") else ""
    name = esc(cfg["name"])
    partners = '<a href="/partners/">For clinics (한국어)</a>' if cfg.get("partners_page") else ""
    wl = waitlist_cfg(cfg)
    waitlist_link = f'<a href="/waitlist/">Booking help ({wl["year"]})</a>' if wl else ""
    wordmark = f'<span class="wm"><b>{name}</b><small>KOREA</small></span>'  # 워드마크: Skinbound + 자간 넓힌 KOREA
    # 시술별 목록 (2026-11-10, site_links) — 목록 페이지가 있을 때만 머리말·꼬리말에
    nav_treat = '<a href="/treatments/">Treatments</a>' if cfg.get("_treatments") else ""
    foot_treat = "".join(f'<a href="/treatments/{site_links.treatment_slug(k)}/">{esc(n)}</a>'
                         for k, n in (cfg.get("_treatments") or [])[:4])
    foot_treat += '<a href="/treatments/">All treatments</a>' if cfg.get("_treatments") else ""
    # 한국 시술 검색 관심도 (2026-11-17, naver_trends) — 페이지가 있을 때만
    nav_trend = f'<a href="/{naver_trends.PATH}/">Trends</a>' if cfg.get("_trends") else ""
    foot_trend = f'<a href="/{naver_trends.PATH}/">Korea treatment trends</a>' if cfg.get("_trends") else ""
    return f"""<!doctype html>
<html lang="{lang or cfg.get('language', 'en')}" data-palette="{esc(cfg.get('palette') or 'green')}"><head>{''.join(head)}</head>
<body><header class="hd"><div class="wrap hd-in"><a class="brand" href="/" aria-label="{name} Korea"><img src="/icon-192.png" alt="" width="49" height="49">{wordmark}</a>
<nav><a href="/#guides">Guides</a>{nav_treat}{nav_trend}<a href="/#trip">Seoul &amp; recovery</a><a href="/about/">About</a></nav>
</div></header>
<main>{body}</main>
<footer class="ft"><div class="wrap ft-in"><div><span class="brand"><img src="/icon-inverse-192.png" alt="" width="49" height="49">{wordmark}</span>
<p>{esc(cfg['description'])} AI-assisted content — not medical advice. Always consult a licensed doctor.
Sponsored posts are clearly labeled advertisements.</p></div>
<div><h4>Guides</h4><a href="/#guides">Latest guides</a><a href="/#trip">Seoul &amp; recovery</a>{foot_treat}{foot_trend}<a href="/rss.xml">RSS</a>{data_link}{waitlist_link}</div>
<div><h4>About</h4><a href="/about/">About</a><a href="{POLICY_PATH}">Editorial &amp; advertising policy</a><a href="/privacy/">Privacy</a>{contact}{partners}</div></div></footer>
</body></html>"""

def organization(cfg: dict) -> dict:
    """브랜드 정보 — 공식 SNS 계정(sameAs)을 붙여 검색·AI 가 같은 브랜드로 묶게 한다."""
    base = base_url(cfg)
    op = cfg.get("operator") or {}
    place = {k: v for k, v in (("addressLocality", op.get("city")), ("addressCountry", op.get("country"))) if v}
    return {"@type": "Organization", "name": cfg["name"], **({"url": base + "/"} if base else {}),
            **({"legalName": op["legal_name"]} if op.get("legal_name") else {}),
            **({"foundingDate": str(op["since"])} if op.get("since") else {}),
            **({"address": {"@type": "PostalAddress", **place}} if place else {}),
            **({"sameAs": list(cfg["social_profiles"])} if cfg.get("social_profiles") else {})}


def operator_html(cfg: dict) -> str:
    """About 의 "Who runs" 단락 (site.yaml operator, 2026-11-17 운영자 결정). 지금은 "서울의 독립 매체"까지만 밝히고,
    법인 설립 뒤 legal_name·representative·business_no·address 를 채우면 그대로 나온다. 선: 유치사업자 등록번호
    (facilitator_no)가 없으면 등록 전이라 상담·예약 연결을 하지 않는다고 쓴다 — 등록된 것처럼 읽히는 문구를 내지 않는다."""
    op = cfg.get("operator") or {}
    if not op.get("description") and not op.get("legal_name"):
        return ""
    esc, name = html.escape, html.escape(cfg["name"])
    since = ""
    if op.get("since"):
        y, _, m = str(op["since"]).partition("-")
        since = f" It has been publishing since {MONTHS[int(m) - 1] + ' ' if m else ''}{esc(y)}."
    if op.get("legal_name"):
        ids = [f"business registration no. {esc(str(op['business_no']))}" if op.get("business_no") else "",
               f"representative: {esc(op['representative'])}" if op.get("representative") else ""]
        ids = "; ".join(x for x in ids if x)
        who = (f"{name} is operated by <strong>{esc(op['legal_name'])}</strong>" + (f" ({ids})" if ids else "")
               + (f", {esc(op['address'])}" if op.get("address") else "") + ".")
    else:
        who = f"{name} is run by {esc(op['description'])}."
    if op.get("facilitator_no"):
        status = (f"The operator is a registered foreign-patient facilitator in Korea (registration no. "
                  f"{esc(str(op['facilitator_no']))}).")
    else:
        status = ("We are not a clinic or a medical professional, and we are not a registered foreign-patient facilitator, "
                  "so we do not arrange consultations, bookings or referrals.")
        if (cfg.get("waitlist") or {}).get("enabled"):
            status += (f" A company for a booking-help service is planned for {int(cfg['waitlist'].get('launch_year') or 2027)}; "
                       "once it is registered, its legal name, registration numbers and representative will be listed here.")
    links = [f'<a href="mailto:{esc(cfg["contact_email"])}">{esc(cfg["contact_email"])}</a>'] if cfg.get("contact_email") else []
    for url in cfg.get("social_profiles") or []:
        label = {"threads.com": "Threads", "threads.net": "Threads", "x.com": "X", "instagram.com": "Instagram"}.get(
            (urlparse(url).hostname or "").removeprefix("www."))
        if label and url.startswith("https://"):
            links.append(f'<a href="{esc(url)}" rel="me">{label}</a>')
    reach = f"<p>Contact and official accounts: {' · '.join(links)}</p>" if links else ""
    return f"<h2>Who runs {name}</h2><p>{who}{since} {status}</p>{reach}"


def updates_html(posts: list[dict]) -> str:
    """About 의 정정·수정 기록 — 처음 게시 뒤 본문·사실이 바뀐 글 (track_modified 가 남긴 수정 시각)."""
    changed = sorted((p for p in posts if (p.get("modified") or p["date"]) > p["date"]), key=lambda p: p["modified"], reverse=True)
    rows = "".join(f'<li>{html.escape(p["modified"][:10])} — <a href="/{html.escape(p["slug"])}/">'
                   f'{html.escape(p["draft"]["blog"].get("title") or p["slug"])}</a></li>' for p in changed[:30])
    return rows and f"<p>Posts changed after they were first published:</p><ul>{rows}</ul>"


def funding_html(posts: list[dict], now: datetime | None = None) -> str:
    """About 의 수익 현황 한 줄 — 숫자는 게시된 글에서 코드가 센다 (스폰서 글·코스 광고 카드·제휴 링크가 붙은 글)."""
    at = (now or datetime.now(timezone.utc)).astimezone(KST)
    sponsored = sum(1 for p in posts if p["draft"].get("sponsor"))
    ads = sum(1 for p in posts if route_ad_sponsor(p))
    aff = sum(1 for p in posts if not p["draft"].get("sponsor") and affiliates.applies(p["draft"]) and affiliates.products(p["draft"]))
    return (f"<p>As of {MONTHS[at.month - 1]} {at.year}, this site has {len(posts)} published guides: {sponsored} sponsored or partner "
            f"posts, {ads} guides carrying a clinic ad card and {aff} skincare guides with affiliate links. "
            "We have no other income from clinics.</p>")


def post_jsonld(cfg: dict, post: dict, sources: list[dict], faq: list[dict]) -> list[dict]:
    draft, blog = post["draft"], post["draft"]["blog"]
    base = base_url(cfg)
    org = organization(cfg)
    article = {
        "@context": "https://schema.org",
        "@type": ["Article", "MedicalWebPage"],
        "headline": blog.get("title", ""),
        "description": blog.get("meta_description", ""),
        "datePublished": post["date"],
        "dateModified": post.get("modified") or post["date"],
        "author": {**org, "name": cfg["byline"]},
        "publisher": org,
        "inLanguage": cfg.get("language", "en"),
        "citation": [s["url"] for s in sources],
        "keywords": ", ".join(draft.get("topic", {}).get("keywords", [])),
    }
    if base:
        article["url"] = f"{base}/{post['slug']}/"
    if draft.get("sponsor"):
        s = draft["sponsor"]
        article["sponsor"] = {"@type": "MedicalOrganization", "name": s["name_en"], "url": s["official_url"]}
    out = [article]
    if base:  # 홈 › 글 — 검색 결과의 경로 표시용
        out.append({"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": cfg["name"], "item": base + "/"},
            {"@type": "ListItem", "position": 2, "name": blog.get("title", ""), "item": article["url"]}]})
    if faq:
        out.append({"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": f["q"], "acceptedAnswer": {"@type": "Answer", "text": f["a"]}} for f in faq]})
    return out


WAITLIST_TIMINGS = [("unsure", "Not sure when yet"), ("2027h1", "Visiting Jan–Jun 2027"), ("2027h2", "Visiting Jul–Dec 2027"),
                    ("later", "2028 or later")]  # 값은 tracker/src/logic.js WAITLIST_TIMINGS 와 같아야 한다


def waitlist_cfg(cfg: dict) -> dict | None:
    """대기 명단 설정 — site.yaml waitlist.enabled 이고 추적기 주소(TRACKER_URL)가 있을 때만. 없으면 양식을 만들지 않는다
    (받을 곳 없는 양식을 내지 않게)."""
    wl = cfg.get("waitlist") or {}
    endpoint = (os.environ.get("TRACKER_URL") or "").rstrip("/")
    if not wl.get("enabled") or not endpoint.startswith("https://"):
        return None
    return {"endpoint": endpoint + "/w", "year": int(wl.get("launch_year") or 2027)}


def waitlist_html(cfg: dict, path: str) -> str:
    """대기 명단 양식 (2026-11-10). 이메일·방문 예정 시기만 받고 추적기(/w)에 저장한다 — 국가는 Cloudflare 가 붙인다.
    문구의 선: 서비스는 "계획"이고 유치업 등록 법인이 운영한다고만 쓴다. 등록 전에는 상담·예약 연결을 하지 않는다고 밝힌다
    (기획서 12-3 시스템의 선). 병원·시술 이름, 할인·혜택 문구를 넣지 않는다."""
    wl = waitlist_cfg(cfg)
    if not wl:
        return ""
    esc = html.escape
    options = "".join(f'<option value="{v}">{esc(label)}</option>' for v, label in WAITLIST_TIMINGS)
    contact = esc(cfg.get("contact_email") or "")
    return f"""<aside class="wl" id="waitlist"><p class="kicker">Planned for {wl['year']}</p>
<strong class="wl-h">Want help booking your treatment trip?</strong>
<p>From {wl['year']} we plan to offer a booking-help service for international visitors, run by a company registered in
Korea as a foreign-patient facilitator. Leave your email and we will write to you once when it opens.
Until then we do not arrange consultations or bookings.</p>
<form method="post" action="{esc(wl['endpoint'])}">
<input type="email" name="email" required maxlength="254" placeholder="you@example.com" autocomplete="email" aria-label="Email address">
<select name="timing" aria-label="When are you thinking of visiting Korea?">{options}</select>
<input class="hp" type="text" name="website" tabindex="-1" autocomplete="off" aria-hidden="true">
<input type="hidden" name="page" value="{esc(path)}">
<label class="ck"><input type="checkbox" name="agree" value="yes" required> Email me when this service opens.
See <a href="/privacy/#waitlist">how we handle your email</a>.</label>
<button class="btn" type="submit">Notify me</button></form>
<p class="meta">One email when the service opens. No newsletter, and we do not pass your email to clinics.
{f"To be removed, write to {contact}." if contact else ""} {policy_link("booking-help", "How the planned service will work")}</p></aside>"""


def render_waitlist(cfg: dict, thanks: bool = False) -> str:
    wl = waitlist_cfg(cfg)
    if thanks:
        body = (f'<h1>You are on the list</h1><p>Thank you. We will send one email when the booking-help service opens '
                f'(planned for {wl["year"]}). Until then, the guides stay free to read.</p>'
                '<p><a class="btn" href="/#guides">Back to the guides</a></p>')
        return page(cfg, f"You are on the list — {cfg['name']}", f'<div class="page">{body}</div>', path="/waitlist/thanks/", noindex=True)
    body = (f'<h1>Booking help, planned for {wl["year"]}</h1>'
            '<p class="err" id="wl-err" hidden>Please check the email address and tick the box, then try again.</p>'
            + waitlist_html(cfg, "/waitlist/")
            + '<script>if(/[?&]e=1/.test(location.search))document.getElementById("wl-err").hidden=false</script>')
    return page(cfg, f"Booking help ({wl['year']}) — {cfg['name']}", f'<div class="page wl-page">{body}</div>', path="/waitlist/", noindex=True)


def registry_box(registry_url: str | None) -> str:
    href = html.escape(registry_url or REGISTRY_URL)
    return (f'<aside class="box"><strong>Looking for a clinic?</strong> Check whether a clinic is registered for '
            f'international patients on the government-run <a href="{href}" rel="nofollow noopener" target="_blank">Medical Korea '
            f'registry</a>. We don\'t recommend or rank individual clinics.</aside>')


def _post_text(draft: dict) -> str:
    return " ".join([draft["blog"].get("title", ""), " ".join((draft.get("topic") or {}).get("keywords", [])),
                     draft["blog"].get("markdown", "")])


def clinic_link_key(draft_id: str, cid: str) -> str:
    return f"{CLINIC_KEY}:{draft_id}:{cid}"


def google_map_url(name: str, addr: str) -> str:
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(f"{name} {addr}".strip())


def naver_map_url(name: str, addr: str) -> str:
    """상호 + 시·군·구만 — 층·건물명·(동)까지 붙은 전체 주소를 같이 넣으면 네이버 지도 검색이 장소를 못 찾는다."""
    words = addr.split()
    area = []
    for w in words[1:]:
        if not re.fullmatch(r"[가-힣]+[시군구]", w):
            break
        area.append(w)
    return "https://map.naver.com/p/search/" + urllib.parse.quote(" ".join([name, *area]).strip())


CONTACT_LABEL = {"naver_booking": "Naver booking", "site_booking": "booking page", "kakao": "KakaoTalk", "whatsapp": "WhatsApp",
                 "line": "LINE", "site_form": "inquiry form", "instagram": "Instagram", "wechat": "WeChat", "email": "email"}
CONTACT_ROLE = {"booking": "booking", "consult": "consultation", "sns": "social media", "phone": "international desk"}
CONTACT_ICON = {"kakao": "K", "line": "L", "whatsapp": "W", "wechat": "我", "naver_booking": "N", "instagram": "I",
                "site_booking": "📅", "site_form": "✉", "tel": "☎", "email": "✉"}   # 색은 CSS (.contacts a[data-i])
CONTACT_NOTE = ("We do not book, arrange or receive any information about your contact with a clinic. "
                "Contact links are not shown to visitors in Korea.")


def contact_row_html(entry: dict, urls: dict[str, str] | None = None) -> str:
    """등록 기관의 공식 채널 한 줄 (예약 → 상담 → SNS → 국제진료센터 전화·이메일, pipeline/clinic_contacts.py).
    한국 방문자에게는 숨긴다 (data-geo-ad — 외국인환자 유치 국내 광고 시비 차단, 의료법 §56②12). 링크 이름 = 영문 등록 이름."""
    esc = html.escape
    groups: dict[str, list[str]] = {}
    for c in entry["channels"]:
        direct = c["type"] in ("tel", "email")
        label = c.get("label") if c["type"] == "tel" else CONTACT_LABEL[c["type"]]
        href = c["url"] if direct else (urls or {}).get(f"{entry['no']}:{c['type']}") or c["url"]
        target = "" if direct else ' target="_blank"'
        icon = f' data-i="{CONTACT_ICON[c["type"]]}"' if c["type"] in CONTACT_ICON else ""
        groups.setdefault(c["role"], []).append(
            f'<a href="{esc(href)}" rel="nofollow noopener"{target}{icon} aria-label="{esc(entry["name_en"])}: {esc(label)}">{esc(label)}</a>')
    if not groups:
        return ""
    parts = " · ".join(" · ".join(links) + f" ({CONTACT_ROLE[role]})" for role, links in groups.items())
    return f'<p class="contacts" data-geo-ad hidden>{esc(entry["name_en"])}: {parts}</p>'


def clinic_directory_html(post: dict, clinic_urls: dict[str, str] | None = None, cfg: dict | None = None,
                          contact_urls: dict[str, str] | None = None) -> str:
    """여행 글 코스 주변 피부과 전부 (심평원 공공데이터, 거리순, 추천·순위 없음, 광고주 표시). pipeline/clinics.py
    clinic_urls: 병원 id → 추적 링크. 없으면 병원 사이트로 바로 — 어느 쪽이든 모든 병원에 같은 'website' 링크.
    cfg clinic_contacts (2026-11-30): 모든 병원에 네이버 지도, 검증을 통과한 등록 외국인환자 유치 기관에만 등록 표시와
    그 병원 공식 채널 줄 (순서·모양은 그대로, 한국 방문자에게 채널 숨김)."""
    # 0곳인 정류장은 내지 않는다 — "all 0 clinics" 가 실제로 비어서인지 갱신 실패인지 독자는 모른다 (2026-12-14 갱신 실패)
    stops = [s for s in clinics.directory(_post_text(post["draft"])) if s["clinics"]]
    if not stops:
        return ""
    esc = html.escape
    # 의사 수는 켰을 때만, 그리고 값이 있는 목록에만 (예전 캐시엔 없다 — 다음 갱신부터 채워진다)
    show_doctors = bool((cfg or {}).get("clinic_doctors")) and any(c.get("doctors") for s in stops for c in s["clinics"])
    public = clinic_contacts.public() if (cfg or {}).get("clinic_contacts") else None
    registered = public["by_hira"] if public else None
    parts = []
    for stop in stops:
        rows = []
        for c in stop["clinics"]:
            ad = c["advertiser"]
            tag = f' <span class="badge">Advertiser</span>' if ad else ""
            maps = (f'<a href="{esc(google_map_url(c["name"], c["addr"]))}" rel="nofollow noopener" target="_blank">'
                    f'{"Google Maps" if registered is not None else "map"}</a>')
            if registered is not None:
                maps += f' · <a href="{esc(naver_map_url(c["name"], c["addr"]))}" rel="nofollow noopener" target="_blank">Naver Map</a>'
            site = (clinic_urls or {}).get(clinics.clinic_id(c)) or clinics.website(c)
            site_link = f' · <a href="{esc(site)}" rel="nofollow noopener" target="_blank">website</a>' if site else ""
            reg = (registered or {}).get(clinics.clinic_id(c))
            reg_tag = f' ({esc(reg["name_en"])}) <span class="reg">Listed in the official registry</span>' if reg else ""
            docs = f'{doctors_text(c.get("doctors"))} · ' if show_doctors and c.get("doctors") else ""
            rows.append(f'<li>{esc(c["name"])}{reg_tag}{tag} <span class="meta">{esc(c["type"])} · {esc(c["district"])} · '
                        f'{docs}{c["distance_m"]} m · {maps}{site_link}</span>{contact_row_html(reg, contact_urls) if reg else ""}</li>')
        shown = len(stop["clinics"])
        count = (f"all {stop['total']}" if shown == stop["total"] else f"the {shown} closest of {stop['total']}")
        parts.append(f'<details><summary>Near {esc(stop["name"])}: {count} clinics offering dermatology within '
                     f'{stop["radius_m"]} m</summary><ol>{"".join(rows)}</ol></details>')
    fetched = max(s["fetched_at"] for s in stops)
    contacts_note = (f'"Listed in the official registry" marks clinics in the Korean government\'s '
                     f'<a href="{REGISTRY_URL}" rel="nofollow noopener" target="_blank">registry of medical institutions for '
                     f'international patients</a>; for them we show the booking or contact channels the clinic publishes on its own '
                     f'website, its Naver business listing or in the registry, in the same form for every clinic. {CONTACT_NOTE} '
                     + (f'<a href="{CLINICS_PATH}">All registered clinics by region</a>. ' if public["list"] else "")
                     ) if registered is not None else ""
    return (f'<section class="box clinics"><h2>Dermatology clinics near this route</h2>'
            f'<p class="meta">Every clinic listed in the Korean government\'s public health-insurance facility data (HIRA) '
            f'with a dermatology department within the radius, sorted by distance only (as of {esc(fetched)}). '
            f'We do not recommend, rank or review clinics; names are shown in Korean as registered. '
            f'Website links are the addresses listed in the same public data, shown for every clinic that has one. '
            f'"Advertiser" marks clinics that pay us for labeled ads — it does not change their place in the list. '
            f'{DOCTORS_NOTE + " " if show_doctors else ""}{contacts_note}Check a clinic\'s status on the official registry before booking. {policy_link("clinic-lists")}</p>'
            f'{"".join(parts)}</section>')


DOCTORS_NOTE = ("Doctor numbers are the medical doctors each clinic reports to HIRA; \"specialists\" counts doctors board-certified "
                "in any specialty, not only dermatology.")


def doctors_text(d: dict | None) -> str:
    """심평원 의사 수 한 줄 ("2 doctors (1 specialist)") — 모든 병원에 같은 형식, 숫자만 (2026-12-23, site.yaml clinic_doctors)."""
    if not d:
        return ""
    n, s = d["doctors"], d["specialists"]
    return f'{n} doctor{"s" if n != 1 else ""} ({s} specialist{"s" if s != 1 else ""})'


BASIS_LABEL = {"dermatology": "dermatology department (HIRA)", "plastic_surgery": "plastic surgery department (HIRA)",
               "aesthetic": "lists aesthetic treatments on its own website"}


def registry_month(as_of: str) -> str:
    """등록 목록 기준일 "10. 2026" → "October 2026" (형식이 다르면 그대로)."""
    m = re.fullmatch(r"\s*(\d{1,2})\.\s*(\d{4})\s*", as_of or "")
    return f"{calendar.month_name[int(m[1])]} {m[2]}" if m and 1 <= int(m[1]) <= 12 else (as_of or "-")


def render_clinics_page(cfg: dict, data: dict, urls: dict[str, str] | None = None) -> str:
    """/clinics/ — 등록 외국인환자 유치 기관 중 피부과·성형외과·미용 시술 기관 전부 (2026-11-30, pipeline/clinic_contacts.py).
    순서는 영문 등록 이름 A–Z 고정, 지역으로 거르기만 한다. 추천·순위·후기·가격·시술로 거르기 없음. 채널 줄은 한국 방문자에게 숨김."""
    esc = html.escape
    try:
        advertisers = list(sponsors.load().values())
    except sponsors.SponsorError:
        advertisers = []
    rows, regions, letters = [], {}, set()
    show_doctors = bool(cfg.get("clinic_doctors")) and any(x.get("doctors") for x in data["list"])
    for x in data["list"]:
        r_key, d_key = re.sub(r"[^a-z]", "", x["region"].lower()), re.sub(r"[^a-z]", "", x["district"].lower())
        regions.setdefault(r_key, x["region"])
        q = (x["name_ko"], x["addr_ko"]) if x["name_ko"] else (x["name_en"], x["address"])
        ad = clinics.advertiser({"url": x.get("website", ""), "name": x["name_ko"] or x["name_en"]}, advertisers)
        where = ", ".join(v for v in (x["district"], x["region"]) if v)
        letter = x["name_en"][:1].upper() if x["name_en"][:1].isascii() and x["name_en"][:1].isalpha() else "#"
        letters.add(letter)
        docs = f'{doctors_text(x.get("doctors"))} · ' if show_doctors and x.get("doctors") else ""
        rows.append(f'<li data-r="{r_key}" data-d="{d_key}" data-dn="{esc(x["district"])}" data-l="{letter}"><strong>{esc(x["name_en"])}</strong>'
                    + (f' <span lang="ko">{esc(x["name_ko"])}</span>' if x["name_ko"] else "")
                    + (' <span class="badge">Advertiser</span>' if ad else "")
                    + f'<br><span class="meta">{esc(x["type"])} · {esc(where)} · {docs}{esc("; ".join(BASIS_LABEL[b] for b in x["basis"]))} · '
                    f'<a href="{esc(naver_map_url(*q))}" rel="nofollow noopener" target="_blank">Naver Map</a> · '
                    f'<a href="{esc(google_map_url(*q))}" rel="nofollow noopener" target="_blank">Google Maps</a></span>'
                    + contact_row_html(x, urls) + "</li>")
    az = "".join(f'<button type="button" data-l="{c}" aria-pressed="false">{"0–9" if c == "#" else c}</button>'
                 for c in sorted(letters, key=lambda c: (c != "#", c)))
    options = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in sorted(regions.items(), key=lambda kv: kv[1].casefold()))
    title = "Dermatology and Aesthetic Clinics Registered for International Patients"
    summary = (f"{len(rows)} clinics in Korea's official registry of medical institutions for international patients with a dermatology "
               f"or plastic surgery department, or aesthetic treatments listed on their own websites. Alphabetical; not a recommendation.")
    partial = len(rows) < data.get("eligible", 0)  # 검증을 통과한 층만 나오는 동안 "Every" 라고 쓰지 않는다
    body = f"""<div class="page"><h1>{esc(title)}</h1>
<p>{"Clinics" if partial else "Every clinic"} in the Korean government's <a href="{REGISTRY_URL}" rel="nofollow noopener" target="_blank">Medical Korea registry</a>
of medical institutions for international patients (as of {esc(registry_month(data["as_of"]))}) that {"have" if partial else "has"} a dermatology or plastic surgery
department in Korea's public health-insurance data (HIRA), or that {"list" if partial else "lists"} at least two aesthetic treatments on {"their" if partial else "its"} own website.
{f"We add clinics group by group as sample checks of the collected contact links pass: {len(rows)} of {data['eligible']} so far. " if partial else ""}The order is alphabetical by registered English name and never changes for payment. We do not recommend, rank or review clinics.
"Advertiser" marks clinics that pay us for labeled ads; it changes nothing else.</p>
{f'<p>{esc(DOCTORS_NOTE)} Doctor numbers as of {esc(data.get("hira_as_of") or "-")}.</p>' if show_doctors else ""}
<p>Booking and contact links are the ones each clinic publishes on its own official website or Naver business listing, or the
international desk listed in the registry. <strong>{esc(CONTACT_NOTE)}</strong> Check a clinic's registration on the official registry
before you go. {policy_link("registered-clinics")}</p>
<form class="cfilter" id="cf" hidden><label>Region <select id="cf-r"><option value="">All regions</option>{options}</select></label>
<label>District <select id="cf-d"><option value="">All districts</option></select></label>
<div class="az" id="cf-l" role="group" aria-label="First letter"><button type="button" data-l="" aria-pressed="true">All</button>{az}</div></form>
<ol class="clist" id="cf-list">{"".join(rows)}</ol></div>
<script>(function(){{var f=document.getElementById("cf"),r=document.getElementById("cf-r"),d=document.getElementById("cf-d"),
li=[].slice.call(document.querySelectorAll("#cf-list>li"));f.hidden=false;
function opts(){{var seen={{}},list=[];li.forEach(function(e){{var k=e.getAttribute("data-d");
if(k&&!seen[k]&&(!r.value||e.getAttribute("data-r")===r.value)){{seen[k]=1;list.push([e.getAttribute("data-dn"),k])}}}});
list.sort();d.innerHTML='<option value="">All districts</option>';list.forEach(function(x){{var o=document.createElement("option");
o.value=x[1];o.textContent=x[0];d.appendChild(o)}})}}
var l="",bs=[].slice.call(document.querySelectorAll("#cf-l button"));
function show(){{li.forEach(function(e){{e.hidden=!!((r.value&&e.getAttribute("data-r")!==r.value)||(d.value&&e.getAttribute("data-d")!==d.value)||(l&&e.getAttribute("data-l")!==l))}})}}
bs.forEach(function(b){{b.onclick=function(){{l=b.getAttribute("data-l");bs.forEach(function(x){{x.setAttribute("aria-pressed",x===b?"true":"false")}});show()}}}});
r.onchange=function(){{opts();show()}};d.onchange=show;opts()}})();</script>{geo_ad_script(cfg)}"""
    jsonld = [{"@context": "https://schema.org", "@type": "ItemList", "name": title, "numberOfItems": len(rows),
               "itemListOrder": "https://schema.org/ItemListOrderAscending",
               "itemListElement": [{"@type": "ListItem", "position": i, "name": x["name_en"]} for i, x in enumerate(data["list"], 1)]}]
    return page(cfg, f"{title} — {cfg['name']}", body, path=CLINICS_PATH, description=summary, jsonld=jsonld)


def route_ads_file() -> Path:
    return content_dir() / "site" / "route_ads.json"


def route_ad_sponsor(post: dict) -> dict | None:
    """중립 여행 글의 코스 광고 카드에 들어갈 광고주 1곳 (없으면 None). 글 하나 = 광고주 하나 (독점 지면).
    조건: route_ad 계약·광고 문구 병원 확인·계약 기간·코스 정류장과 같은 권역.
    배정은 content/site/route_ads.json 에 고정 — 계약 기간 동안 그 글은 그 광고주 것 (새 광고주가 와도 안 바뀜).
    새 글은 같은 권역 광고주 중 배정된 글이 가장 적은 곳에. 권역 독점(route_ad.exclusive) 광고주는 그 권역 글 전부."""
    draft = post["draft"]
    if draft.get("sponsor") or draft.get("content_type") not in CLINIC_LIST_AXES:
        return None
    try:
        registered = sponsors.load().values()
    except sponsors.SponsorError as e:
        log.warning("스폰서 목록 오류 — 코스 광고 생략: %s", e)
        return None
    from pipeline import attractions
    catalog = attractions.load()
    text = " ".join([draft["blog"].get("title", ""), draft["blog"].get("markdown", "")])
    zones = {catalog[a]["zone"] for a in clinics.stops_for(text)}
    candidates = sorted((s for s in registered if s.get("route_ad") and s.get("zone") in zones
                         and not sponsors.problems(s)), key=lambda s: s["id"])
    exclusive = [s for s in candidates if s["route_ad"]["exclusive"]]
    candidates = exclusive or candidates
    if not candidates:
        return None
    assigned = load_json(route_ads_file()) if route_ads_file().exists() else {}
    current = assigned.get(draft["id"])
    by_id = {s["id"]: s for s in candidates}
    if current in by_id:
        return by_id[current]
    load = {s["id"]: sum(1 for v in assigned.values() if v == s["id"]) for s in candidates}
    chosen = min(candidates, key=lambda s: (load[s["id"]], s["id"]))
    assigned[draft["id"]] = chosen["id"]
    save_json(route_ads_file(), assigned)
    return chosen


def route_ad_html(cfg: dict, sponsor: dict | None, tracked_url: str | None) -> str:
    """조용한 광고 카드: 작게·본문 뒤에, 표시는 분명히 ("Ad"). 설정한 나라(기본 KR)에서는 보이지 않는다 (해외 대상 광고)."""
    if not sponsor or not (cfg.get("route_ads") or {}).get("enabled", True):
        return ""
    esc = html.escape
    href = esc(tracked_url or sponsor["official_url"])
    tagline = sponsor["route_ad"].get("tagline") or ""
    area = sponsor.get("area") or ""
    label = "Ad · Partner (unpaid pilot)" if sponsors.is_pilot(sponsor) else "Ad · Sponsored"
    return (f'<aside class="adcard" data-geo-ad hidden><span class="badge">{label}</span> '
            f'<strong>{esc(sponsor["name_en"])}</strong>{" — " + esc(tagline) if tagline else ""}'
            f'{" · " + esc(area) if area else ""} · <a href="{href}" rel="sponsored noopener" target="_blank">Official website</a>'
            f'<br><span class="meta">Advertisement. Not a recommendation; it does not affect the clinic list or this guide. '
            f'{policy_link("ad-cards")}</span>'
            f'</aside>')


def geo_ad_script(cfg: dict) -> str:
    """광고 카드는 기본 숨김 → 방문 국가가 제외 국가가 아니면 표시 (Cloudflare /cdn-cgi/trace). 확인 실패 시 숨김 유지."""
    hide = [c.upper() for c in (cfg.get("route_ads") or {}).get("hide_in_countries", ["KR"])]
    return ('<script>(function(){var a=document.querySelectorAll("[data-geo-ad]");if(!a.length)return;'
            'fetch("/cdn-cgi/trace").then(function(r){return r.text()}).then(function(t){var m=/loc=([A-Z]{2})/.exec(t);'
            f'if(m&&{json.dumps(hide)}.indexOf(m[1])<0)a.forEach(function(e){{e.hidden=false}})}}).catch(function(){{}})}})();</script>')


def source_type(url: str) -> str:
    """출처 종류 표시 (글 아래 출처 목록) — 독자가 출처의 무게를 한눈에 보게."""
    host = hostname(url)
    if any(h in host for h in ("ncbi.nlm.nih.gov", "pubmed", "doi.org", "sciencedirect", "springer", "wiley", "jamanetwork",
                               "nature.com", "bmj.com", "thelancet", "jaad.org", "mdpi.com", "frontiersin")):
        return "Peer-reviewed"
    if host.endswith((".gov", ".go.kr", ".gov.uk", ".gc.ca", ".europa.eu")) or "who.int" in host:
        return "Government"
    if any(h in host for h in ("aad.org", "bad.org.uk", "asds.net", "plasticsurgery.org", "dermnetnz.org", "kda.or.kr")):
        return "Professional society"
    if any(h in host for h in ("visitseoul", "visitkorea", "korea.net")):
        return "Official tourism"
    return ""


# 독자가 먼저 묻는 순서 (2026-11-21): 아픈 정도 → 걸리는 시간 → 회복 → 횟수 → 위험, 원리는 뒤 (상자는 5줄까지)
GLANCE_KINDS = [("pain", "What it feels like"), ("duration", "How long it takes"), ("downtime", "Recovery & aftercare"),
                ("sessions", "Typical course"), ("risk", "Risk to ask about"), ("mechanism", "What it is"),
                ("suitability", "Who it's for"), ("price", "Price range")]


def glance_html(draft: dict, sources: list[dict]) -> str:
    """요약 상자 — 새 문장을 만들지 않고, 원문 대조를 통과해 본문에 인용된 사실을 종류별로 하나씩 그대로 보여 준다."""
    cited = set(re.findall(r"\[(F\d+)\]", draft["blog"].get("markdown", "")))
    number = {s["url"]: i for i, s in enumerate(sources, 1)}
    rows = []
    for kind, label in GLANCE_KINDS:
        fact = next((f for f in draft.get("facts", []) if f.get("kind") == kind and f["id"] in cited and f.get("url") in number), None)
        if fact:
            n = number[fact["url"]]
            rows.append(f'<dt>{label}</dt><dd>{html.escape(fact["text"])} <a class="ref" href="{html.escape(fact["url"])}" '
                        f'rel="noopener" target="_blank">{n} · {html.escape(hostname(fact["url"]))}</a></dd>')
    if len(rows) < 3:
        return ""
    return f'<section class="glance"><p class="label">At a glance</p><dl>{"".join(rows[:5])}</dl></section>'


SHORT_ANSWER_SINCE = "2026-11-21"  # 도입부에서 질문에 바로 답하라는 작성 규칙이 생긴 날 — 그 전 글의 도입부는 상자에 넣지 않는다
REFRESH_KIND = "refresh"  # 2026-12-23 게시 글 일괄 개정(일회성 예외) — 그때 도입부를 짧은 답으로 고친 글도 상자에 넣는다
# 목차는 넓은 화면에선 펼치고 휴대폰에선 접는다 (스크립트가 안 돌면 펼친 채로)
TOC_SCRIPT = ('<script>(function(){var d=document.currentScript.previousElementSibling;'
              'if(d&&window.matchMedia&&matchMedia("(max-width:760px)").matches)d.open=false})()</script>')


def short_answer(draft: dict) -> bool:
    """도입부를 "Short answer" 상자로 보일 글 (개편 C1, 2026-12-23) — 표시만 바뀌고 본문은 그대로. 스폰서 글은 맨 앞이 광고 표시라 제외."""
    return not draft.get("sponsor") and ((draft.get("created_at") or "")[:10] >= SHORT_ANSWER_SINCE
                                         or any(r.get("kind") == REFRESH_KIND for r in draft.get("revisions") or []))


def read_minutes(md: str) -> int:
    return max(1, round(len(re.sub(r"\[F\d+\]", "", md).split()) / 230))


def copy_figures(post: dict, out: Path) -> list[dict]:
    figs = []  # 사람이 승인한 그림만 나간다 (2026-11-01)
    for n, fig in enumerate(importlib.import_module("pipeline.figures").approved(post["path"]), 1):
        src = post["path"] / "figures" / fig["file"]
        if src.exists():
            dest = out / "fig" / f"{post['slug']}-{n}.png"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            figs.append({**fig, "src": f"/fig/{dest.name}"})
    return figs


def insert_figures(body_html: str, figures: list[dict]) -> str:
    """그림을 해당 섹션(h2) 첫 문단 뒤에 넣는다. 섹션을 못 찾으면 넣지 않는다."""
    esc = html.escape
    for fig in figures:
        m = None
        for h in re.finditer(r"<h2[^>]*>(.*?)</h2>", body_html, re.S):
            if re.sub(r"<[^>]+>", "", h.group(1)).strip() == fig.get("after_heading", "").strip():
                m = h
                break
        if not m:
            continue
        end = body_html.find("</p>", m.end())
        at = end + 4 if end >= 0 else m.end()
        cap = esc(fig.get("caption", "")) + (f' <span class="meta">· {esc(fig["source"])}</span>' if fig.get("source") else "")
        block = (f'<figure class="art-fig"><img src="{esc(fig["src"])}" alt="{esc(fig.get("alt", ""))}" width="1200" height="900" '
                 f'loading="lazy"><figcaption>{cap}</figcaption></figure>')
        body_html = body_html[:at] + block + body_html[at:]
    return body_html


def affiliate_badge(draft: dict) -> str:
    """제휴 링크가 있는 글은 목록 카드에도 표시 — 누르기 전에 알 수 있게."""
    return ' <span class="badge">Affiliate links</span>' if affiliates.applies(draft) and affiliates.products(draft) else ""


def buy_html(draft: dict, aff_urls: dict[str, str] | None = None) -> str:
    """화장품 글 끝의 구매 링크 (2026-11-10). 링크 바로 위에 제휴 표시, 미국 가격은 미국 방문자에게만."""
    cfg = affiliates.settings()
    items = affiliates.buyable(affiliates.products(draft), aff_urls) if affiliates.applies(draft) else []
    if not cfg or not items:
        return ""
    esc = html.escape
    rows = []
    for item in items:
        href = (aff_urls or {}).get(item["id"]) or affiliates.global_url(item["id"], cfg)
        price = affiliates.us_price(item["id"])
        rows.append(f'<li><a href="{esc(href)}" rel="sponsored nofollow noopener" target="_blank">{esc(item["name"])}</a>'
                    + (f'<span data-geo-us hidden> · {esc(price)}</span>' if price else "") + "</li>")
    discount = f" {esc(cfg['discount'])}" if cfg.get("discount") else ""
    routed = bool(aff_urls)
    return (f'<section class="buy" id="where-to-buy"><h2>Where to buy online</h2>'
            f'<p class="aff-note"><b>{esc(affiliates.DISCLOSURE_LINKS)}</b>{discount} {policy_link("affiliate")}</p><ul>{"".join(rows)}</ul>'
            '<p class="meta">Olive Young Global ships to many countries but not to the United States. '
            + ("Visitors in the US are sent to Olive Young US instead, which carries a different range, so a product may not be there. "
               if routed else "")
            + "Stock, formulas and prices change.</p></section>")


def geo_us_script() -> str:
    """미국 방문자에게만 [data-geo-us] (미국 가격) 표시 — Cloudflare /cdn-cgi/trace. 확인 실패 시 숨김 유지."""
    return ('<script>(function(){var a=document.querySelectorAll("[data-geo-us]");if(!a.length)return;'
            'fetch("/cdn-cgi/trace").then(function(r){return r.text()}).then(function(t){if(/loc=US\b/.test(t))'
            'a.forEach(function(e){e.hidden=false})}).catch(function(){})})();</script>')


def render_post(cfg: dict, post: dict, tracked_url: str | None = None, registry_url: str | None = None,
                ad_url: str | None = None, clinic_urls: dict[str, str] | None = None, posts: list[dict] | None = None,
                pages: dict[str, list[dict]] | None = None, aff_urls: dict[str, str] | None = None,
                contact_urls: dict[str, str] | None = None) -> str:
    """posts: 사이트에 게시되는 글 전체 — 주면 글 끝에 관련 글(site_links.related_html), pages: 시술별 목록 페이지.
    contact_urls: 등록 기관 공식 채널의 추적 링크 ("<등록번호>:<채널 종류>" → 주소, cfg clinic_contacts 를 켰을 때만 쓴다)."""
    draft = affiliates.retitled(post["draft"], post.get("aff_names"))
    blog = draft["blog"]
    sponsor = draft.get("sponsor")
    md, sources = _numbered_sources(strip_leading_h1(blog["markdown"]), draft.get("facts", []))
    body_html = insert_figures(_rewrite_links(render_markdown(md), sponsor, tracked_url), post.get("figures") or [])
    esc = html.escape
    badge = (f'<span class="badge">{sponsors.label(sponsor)} · Ad by {esc(sponsor["name_en"])}</span>'
             f'<span>{policy_link("sponsored")}</span>') if sponsor else ""
    ad_sponsor = route_ad_sponsor(post)
    buy = "" if sponsor else buy_html(draft, aff_urls)
    clinic_html = (clinic_directory_html(post, clinic_urls, cfg, contact_urls)
                   if not sponsor and draft.get("content_type") in CLINIC_LIST_AXES else "")
    src_items = "".join(
        f'<li id="src-{i}"><a href="{esc(s["url"])}" rel="noopener" target="_blank">{esc(s["title"])}</a> '
        f'<span class="meta">{esc(hostname(s["url"]))}</span>'
        + (f'<span class="stype">{source_type(s["url"])}</span>' if source_type(s["url"]) else "") + "</li>"
        for i, s in enumerate(sources, 1))
    image = post.get("image")
    photo = ""
    if image:
        credit = esc(image.get("credit", ""))
        if credit and image.get("credit_url"):
            credit = f'<a href="{esc(image["credit_url"])}" rel="noopener" target="_blank">{credit}</a>'
        photo = (f'<figure class="wrap art-img"><img src="{esc(image["hero"])}" alt="" width="1600" height="900" '
                 f'fetchpriority="high">{f"<figcaption>{credit}</figcaption>" if credit else ""}</figure>')
    # 사실·출처 개수, 사람 승인 같은 운영 지표는 독자 화면에 내지 않는다 (2026-10-10) — 검수 과정은 About 페이지에서만 설명
    modified = post.get("modified") or post["date"]
    updated = f"<span>Updated {esc(modified[:10])}</span>" if modified[:10] > post["date"][:10] else ""
    heads = H2_WITH_ID.findall(body_html)
    toc = "".join(f'<li><a href="#{i}">{re.sub(r"<[^>]+>", "", t)}</a></li>' for i, t in heads)
    # 첫 소제목 앞 도입부를 요약 상자보다 먼저 — 휴대폰에서 본문 첫 문단이 3.7화면 아래에 있었다 (2026-12-23)
    cut = body_html.find("<h2")
    intro, rest = (body_html[:cut], body_html[cut:]) if cut > 0 else ("", body_html)
    if intro.strip() and short_answer(draft):
        intro = f'<section class="short"><p class="label">Short answer</p>{intro}</section>'
    body = f"""<div class="wrap crumbs"><a href="/#guides">Guides</a> &nbsp;/&nbsp; {esc(category_label(draft))}</div>
<header class="wrap art-hd"><p class="kicker">{esc(category_label(draft))}</p>
<h1>{esc(blog.get('title', ''))}</h1>
{f'<p class="aff-top"><b>Affiliate disclosure:</b> {esc(affiliates.DISCLOSURE_TOP)} <a href="#where-to-buy">Where to buy</a> · {policy_link("affiliate")}</p>' if buy else ""}
{f'<p class="sub">{esc(blog["meta_description"])}</p>' if blog.get("meta_description") else ""}
<div class="ameta">{badge}<span>Published {esc(post['date'][:10])}</span>{updated}<span>{read_minutes(blog.get("markdown", ""))} min read</span></div></header>
{photo}
<div class="wrap art-grid"><aside class="side">{f'<details class="toc" open><summary class="label">On this page</summary><ol>{toc}</ol></details>{TOC_SCRIPT}' if toc else ""}
<div class="doc"><b>Not medical advice.</b> Every medical statement links to its source. Results and side effects vary —
please consult a licensed doctor before any treatment.</div></aside>
<article class="prose">{intro}
{glance_html(draft, sources)}
{rest}
{naver_trends.post_html(post, post.get("trend"))}
{buy}
{registry_box(registry_url) if not sponsor and draft.get("content_type") in REGISTRY_AXES else ""}
{clinic_html}
{route_ad_html(cfg, ad_sponsor, ad_url)}
{site_links.related_html(post, posts, pages) if posts else ""}
{"" if sponsor else waitlist_html(cfg, f"/{post['slug']}/")}
<section class="sources"><h2>Sources</h2><ol>{src_items}</ol></section>
{f'<p class="revised">Last revised {esc(modified[:10])}</p>' if updated else ""}</article></div>{geo_ad_script(cfg) if ad_sponsor or "data-geo-ad" in clinic_html else ""}{geo_us_script() if "data-geo-us" in buy else ""}"""
    faq = extract_faq(strip_leading_h1(blog["markdown"]))
    return page(cfg, f"{blog.get('title', '')} | {cfg['name']}", body, path=f"/{post['slug']}/",
                description=blog.get("meta_description", ""), jsonld=post_jsonld(cfg, post, sources, faq),
                image=f"/og/{post['slug']}.png" if cfg.get("_og_images") else None)


CATEGORY_LABELS = {
    "procedure": "Procedures", "price_guide": "Prices", "how_to": "How-to", "trend": "Trends",
    "review_curation": "What visitors ask", "procedure_travel": "Glowcation", "travel_guide": "Travel",
    "skincare": "Skincare",
}


def category_key(draft: dict) -> str:
    if draft.get("sponsor"):
        return "partner"
    key = draft.get("content_type") or (draft.get("topic") or {}).get("axis", "")
    return key if key in CATEGORY_LABELS else "procedure"


def category_label(draft: dict) -> str:
    return "Partner content" if draft.get("sponsor") else CATEGORY_LABELS[category_key(draft)]


H2_WITH_ID = re.compile(r'<h2 id="([^"]+)">(.*?)</h2>', re.S)


def photo_html(p: dict, size: str = "card") -> str:
    img = (p.get("image") or {}).get(size)
    inner = f'<img src="{html.escape(img)}" alt="" loading="lazy">' if img else ""
    return f'<div class="ph">{inner}</div>'


def card_html(p: dict) -> str:
    esc = html.escape
    draft = p["draft"]
    ad = f' <span class="badge">{sponsors.label(draft["sponsor"])} · Ad</span>' if draft.get("sponsor") else affiliate_badge(draft)
    return (f'<li><a class="card" href="/{p["slug"]}/">{photo_html(p)}<span class="cat">{esc(category_label(draft))}</span>{ad}'
            f'<h3>{esc(draft["blog"].get("title", ""))}</h3><p>{esc(draft["blog"].get("meta_description", ""))}</p>'
            f'<span class="meta">{esc(p["date"][:10])}</span></a></li>')


def render_index(cfg: dict, posts: list[dict]) -> str:
    esc = html.escape
    shown = posts[: cfg.get("posts_on_home", 30)]
    lead, rest = (shown[0], shown[1:]) if shown else (None, [])
    feat = ""
    if lead:
        d = lead["draft"]
        feat = (f'<a class="feat" href="/{lead["slug"]}/">{photo_html(lead, "hero")}<div><span class="cat">{esc(category_label(d))}</span>'
                + (f' <span class="badge">{sponsors.label(d["sponsor"])} · Ad</span>' if d.get("sponsor") else affiliate_badge(d))
                + f'<h3>{esc(d["blog"].get("title", ""))}</h3><p>{esc(d["blog"].get("meta_description", ""))}</p>'
                f'<span class="meta">{esc(lead["date"][:10])} · {read_minutes(d["blog"].get("markdown", ""))} min read</span></div></a>')
    grid = f'<ul class="grid">{"".join(card_html(p) for p in rest)}</ul>' if rest else ""
    # 시술 칩: 시술별 목록 페이지(글 2편 이상, site_links)가 있는 시술만, 3개 이상 모였을 때부터 — 칩마다 그 시술 목록으로
    pages = site_links.treatment_pages(posts)
    chips = "".join(f'<a class="chip" href="/treatments/{site_links.treatment_slug(k)}/">{esc(site_links.short_name(k))}'
                    f'<small>{len(v)}</small></a>' for k, v in list(pages.items())[:8])
    treatments = (f'<section class="sec" id="treatments"><div class="sec-hd"><h2>Start with a treatment</h2>'
                  f'<a class="meta" href="/treatments/">All treatments →</a></div>'
                  f'<div class="chips">{chips}</div></section>') if len(pages) >= 3 else ""
    trips = [p for p in posts if category_key(p["draft"]) in ("procedure_travel", "travel_guide")][:3]
    band = ""
    if trips:
        links = "".join(f'<li><a href="/{p["slug"]}/">{esc(p["draft"]["blog"].get("title", ""))}<span>→</span></a></li>' for p in trips)
        band = (f'<section class="band" id="trip"><div class="wrap band-in"><div><p class="kicker">Glowcation</p>'
                f'<h2>Plan your treatment around your Seoul trip</h2><p>Observation days, sun, flights and quiet places to recover — '
                f'the practical side most guides skip.</p></div><ol>{links}</ol></div></section>')
    hero_img = cfg.get("_hero_image")
    base = base_url(cfg)
    site_ld = {"@context": "https://schema.org", "@type": "WebSite", "name": cfg["name"], "description": cfg["description"],
               **({"url": base + "/"} if base else {}), "publisher": organization(cfg)}
    body = f"""<div class="wrap"><section class="hero"><div><p class="kicker">Skin treatments in Korea, for international visitors</p>
<h1>Korean skin treatments, <em>explained honestly.</em></h1>
<p class="sub">{esc(cfg['description'])}</p>
<a class="btn" href="#guides">Browse the guides</a><a class="tlink" href="/about/">About our guides</a></div>
{f'<figure class="hero-img"><img src="{esc(hero_img)}" alt="" fetchpriority="high"></figure>' if hero_img else ""}</section>
{treatments}
<section class="sec" id="guides"><div class="sec-hd"><h2>Latest guides</h2></div>
{feat or "<p>First guides are coming soon.</p>"}{grid}</section></div>{band}"""
    return page(cfg, f"{cfg['name']} — {cfg['tagline']}", body, path="/", jsonld=[site_ld], image=None)

def render_about(cfg: dict, posts: list[dict] | None = None) -> str:
    name = html.escape(cfg["name"])
    posts = posts or []
    contact = html.escape(cfg.get("contact_email") or "the contact address on this site")
    body = f"""<h1>About {name}</h1>
<p>{html.escape(cfg['description'])}</p>
{operator_html(cfg)}
<h2 id="how">How our guides are made</h2>
<ol><li>Topics come from what international visitors search for and ask about.</li>
<li>An AI model gathers facts, and <strong>every fact must cite a source</strong> — peer-reviewed research, government and
professional-society pages first. Clinic websites are never used as sources for medical claims.</li>
<li>The draft is checked automatically against Korean medical-advertising rules, every source page is fetched and compared
with the claim, and a second AI model from a different company reviews it.</li>
<li>Posts that pass every automated check are published automatically; anything flagged, every sponsored post and
anything involving prices or clinic information is read and approved by a person on our team first. We correct posts
when readers or our checks find a problem.</li></ol>
<p>Our guides are general information, not medical advice, and are not written or reviewed by a doctor. Results and
side effects vary from person to person — always consult a licensed doctor.</p>
<h2>What we never do</h2>
<ul><li>No clinic rankings, "best clinic" lists, patient testimonials or before-and-after photos.</li>
<li>No clinic recommendations or booking links in our independent guides, and no payment from clinics for those guides.</li>
<li>Clinic lists are complete and sorted by distance or alphabet only; clinics cannot pay to be added, removed or moved.</li></ul>
<h2>Advertising and money</h2>
<p>The guides are free to read. We earn money in three labeled ways only: flat-fee sponsored posts by clinics, small flat-fee
clinic ad cards shown to visitors outside Korea, and affiliate links in some skincare guides. None of them changes what an
independent guide says or the order of any clinic list. The <a href="{POLICY_PATH}">editorial and advertising policy</a>
sets out each rule and how many posts carry each kind of income.</p>
<h2>Corrections and updates</h2>
<p>Found something wrong or out of date? Write to {contact} with the page and the sentence. We check it against the
source, fix confirmed errors and show an updated date on the post.</p>
{updates_html(posts) or "<p>No post has been changed after publication so far.</p>"}"""
    return page(cfg, f"About — {cfg['name']}", f'<div class="page">{body}</div>', path="/about/",
                jsonld=[{"@context": "https://schema.org", "@type": "AboutPage", "url": f"{base_url(cfg)}/about/",
                         "about": organization(cfg)}])


def render_partners(cfg: dict) -> str:
    """병원(광고주) 대상 안내 — 한국어, 검색 제외, 꼬리말 링크만 (독자 메뉴엔 없음). site.yaml partners_page: true 일 때만.
    내용은 기획서 12-1-1·12-3 그대로: 정액만, 광고 표시·병원 확인, 중립 글 무영향, 알선·예약 대행 없음. 유입 수치는 약속하지 않는다."""
    esc = html.escape
    contact = cfg.get("contact_email") or ""
    mail = f'<a href="mailto:{esc(contact)}">{esc(contact)}</a>' if contact else "사이트의 연락처"
    body = f"""<p class="kicker">For clinics · 병원 파트너 안내</p>
<h1>해외 방문자에게 병원을 알리는 정직한 방법</h1>
<p>{esc(cfg['name'])}는 한국 피부 시술을 알아보는 영어권 방문자를 위한 정보 매체입니다. 모든 의료 문장에 출처를 달고,
순위·후기·전후 사진 없이 시술과 여행 일정을 함께 안내합니다. 독자는 방한 전, 시술과 병원을 알아보는 단계에 있습니다.</p>
<h2>광고 형태 (정액)</h2>
<ul><li><strong>스폰서 글</strong> — 병원 명의의 광고 글을 제작·게재합니다. 글 상단에 광고 표시, 병원이 최종 문구를 확인하고,
병원 공식 사이트 링크는 광고 링크(rel="sponsored")로 표시됩니다.</li>
<li><strong>코스 광고 카드</strong> — 같은 지역을 다루는 여행 가이드 하단에 작은 카드 1개. "Ad · Sponsored" 표시, 해외 방문자에게만 보이며
글 하나에 광고주 하나입니다.</li>
<li><strong>무상 파일럿</strong> — 최대 6개월. 광고 표시·병원 확인 등 조건은 유료와 같고, 표시 문구만 "unpaid pilot"으로 바뀝니다.</li></ul>
<h2>바뀌지 않는 원칙</h2>
<ul><li>요금은 정액만 받습니다. 클릭·예약·환자 수에 연동된 요금은 없습니다.</li>
<li>광고는 중립 가이드의 본문이나 주변 병원 목록(공공데이터 기준 전체·거리순)에 영향을 주지 않습니다.</li>
<li>순위·추천·후기·전후 사진은 광고에서도 쓰지 않습니다.</li>
<li>상담 연결, 예약 대행, 환자 소개는 하지 않습니다. 독자는 병원 공식 사이트로 직접 이동합니다.</li>
<li>의료광고 사전심의 대상이 되는 경우 심의번호가 있어야 게재합니다. 외국인환자 유치의료기관 등록 병원을 권장합니다.</li></ul>
<h2>보고</h2>
<p>스폰서 글의 조회와 병원 사이트로 이동한 클릭을 채널·국가별로 매월 정리해 드립니다(UTM 포함, 병원 애널리틱스에서도 확인 가능).
개인을 식별하는 정보는 수집하지 않으며, 수치는 보고용일 뿐 요금에 반영되지 않습니다.</p>
<h2>문의</h2><p>{mail} — 병원명, 담당자, 관심 있는 형태를 적어 주세요.</p>"""
    return page(cfg, f"병원 파트너 안내 — {cfg['name']}", f'<div class="page">{body}</div>', path="/partners/",
                description="Skinbound 병원 파트너(광고) 안내", noindex=True, lang="ko")


def render_privacy(cfg: dict) -> str:
    contact = html.escape(cfg.get("contact_email") or "the contact address on this site")
    wl = waitlist_cfg(cfg)
    waitlist_note = (f"""<li id="waitlist"><strong>Booking-help waiting list (optional):</strong> if you leave your email in the
waiting-list form, we store the email address, the visit timing you choose, your country code (from our host), the page you
signed up on and the date. We use it for one purpose: to email you when the booking-help service planned for {wl["year"]} opens.
The service will be run by a company we are setting up in Korea; the list will be handed to that company for this purpose only.
We do not give it to clinics. It is stored with our host (Cloudflare) and kept until you ask us to delete it or until
12 months after the service opens, whichever comes first. To be removed, write to {contact}.</li>""" if wl else "")
    body = f"""<h1>Privacy</h1>
<p>This site does not use advertising cookies or ask you to log in.</p>
<ul><li><strong>Hosting logs:</strong> our host (Cloudflare) processes standard request data such as IP address and browser
type to deliver and protect the site.</li>
<li><strong>Visit statistics:</strong> we use Cloudflare Web Analytics, which counts page views and referring sites without
cookies or tracking you across sites.</li>
<li><strong>Outbound link counts:</strong> some outbound links (clinic websites in sponsored posts and the official clinic registry)
go through our link counter. It records
the date, which post and channel the click came from, the country, and whether it looks automated. We do not store your IP
address; a one-way code that changes every day is used only to count unique visits per day. The clinic's page receives
standard campaign tags (utm_source, utm_medium, utm_campaign) so the clinic can see the visit came from us.</li>
<li><strong>Shopping links:</strong> product links in skincare guides go through the same link counter and then to
Olive Young (Olive Young US for visitors in the US). Olive Young sets its own cookies to credit the purchase to us; its own
privacy policy applies there.</li>
<li><strong>Ad display:</strong> to show clinic ads only to visitors outside Korea, the page asks our host (Cloudflare)
for your country code. Nothing is stored.</li>
{waitlist_note}<li>We do not sell personal information.</li></ul>
<p>Questions: {contact}.</p>"""
    return page(cfg, f"Privacy — {cfg['name']}", f'<div class="page">{body}</div>', path="/privacy/")


def policy_link(anchor: str, text: str = "How this works") -> str:
    """광고 배지·광고 카드·병원 목록·제휴 표시·대기 명단 옆의 정책 링크 (개편 A2, 2026-12-23)."""
    return f'<a class="how" href="{POLICY_PATH}#{anchor}">{html.escape(text)}</a>'


def render_policies(cfg: dict, posts: list[dict]) -> str:
    """편집·광고 정책 (개편 A1, 2026-12-23) — 돈과 목록의 규칙을 한 곳에, 각 표시 옆 링크가 해당 단락으로 온다.
    문구는 코드가 실제로 지키는 규칙만 쓴다 (CLAUDE.md 구조 메모: 병원 목록·등록 기관 채널·광고 카드·스폰서·제휴·시스템의 선).
    예약 도움 단락은 2026-11-26 운영자 결정(개편 계획 5-2) — 요율은 등록 때 정해 출시 전에 이 페이지에 쓴다."""
    esc = html.escape
    contact = esc(cfg.get("contact_email") or "the contact address on this site")
    year = (cfg.get("waitlist") or {}).get("launch_year")
    # 유치업 등록번호(operator.facilitator_no)가 생기면 "등록 전" 문장은 빠진다 — 그때 누가 얼마를 내는지 이 단락에 사람이 채운다
    before = ("" if (cfg.get("operator") or {}).get("facilitator_no") else
              " It is not registered yet, so until then we do not arrange consultations or bookings, and we do not refer anyone to a clinic.")
    registered = f"""<h2 id="registered-clinics">Registered clinics and their contact links</h2>
<ul><li>The <a href="{CLINICS_PATH}">registered clinic list</a> covers clinics in the government's Medical Korea registry of medical
institutions for international patients that have a dermatology or plastic surgery department in HIRA data, or list at least two
aesthetic treatments on their own website. It is alphabetical and never reordered for payment.</li>
<li>Booking and contact links are only the ones a clinic publishes itself — on its official website, its Naver business listing or
in the registry — shown in the same form for every clinic. We add clinics group by group, after sample checks of the collected
links pass.</li>
<li>{esc(CONTACT_NOTE)}</li></ul>""" if cfg.get("clinic_contacts") else ""
    booking = f"""<h2 id="booking-help">Booking help planned for {esc(str(year))}</h2>
<p>We plan to offer a booking-help service for international visitors from {esc(str(year))}, run by a company registered in Korea as a
foreign-patient facilitator.{before} When it opens:</p>
<ul><li>We will not choose a clinic for you. We will only help with a clinic you have chosen.</li>
<li>The terms will be the same for every registered clinic.</li>
<li>Before it opens, this page will say who pays and how much — a fee from you or a commission from the clinic. Any clinic
commission will stay within the rate cap that Korea's Ministry of Health and Welfare sets under Korean law.</li>
<li>Guides and clinic lists will keep the rules on this page, whether or not a clinic works with the service.</li></ul>""" if year else ""
    doctors = ("<li>Each clinic also shows how many medical doctors it reports to HIRA and how many of them are board-certified "
               "specialists in any field — public figures in the same form for every clinic, not a rating.</li>"
               if cfg.get("clinic_doctors") else "")
    body = f"""<h1>Editorial and advertising policy</h1>
<p class="meta">Last reviewed {POLICY_REVIEWED}</p>
<p>{esc(cfg['name'])} is free to read. This page sets out how guides are made, how clinic lists work and every way money comes in,
so you can judge what you read. <a href="/about/">About us</a> explains who runs the site.</p>
<h2 id="independent-guides">Independent guides</h2>
<ul><li>Every medical statement links to a source we checked against the page it came from — peer-reviewed research,
government and professional-society pages first. Clinic websites are never sources for medical claims.</li>
<li>Guides never name, rank or recommend a clinic, and contain no patient testimonials, before-and-after photos or clinic
discounts.</li>
<li>No one pays for a guide or can change its text. Guides are written with AI assistance and checked automatically; anything the
checks flag is read and approved by a person (<a href="/about/#how">how guides are made</a>).</li></ul>
<h2 id="clinic-lists">Clinic lists in route guides</h2>
<ul><li>Some route guides end with every clinic that has a dermatology department within a set distance of the route, taken from
the Korean government's public health-insurance facility data (HIRA) and sorted by distance only.</li>
<li>Clinics cannot pay to be added, removed or moved. "Advertiser" marks clinics that pay us for labeled ads; it changes nothing else.</li>
<li>Every clinic with a website address in the public data gets the same "website" link. These links pass through our link
counter, so we know how many readers went to each clinic's website. We may show a clinic its own count; it never changes the
list, and our fees never depend on it.</li>{doctors}</ul>
{registered}
<h2 id="ad-cards">Clinic ad cards</h2>
<ul><li>Some route guides show one small card labeled "Ad" for a clinic in the same area. It is a flat-fee advertisement, not a
recommendation.</li>
<li>One advertiser per guide. The card does not change the guide's text or the clinic list.</li>
<li>Ad cards are shown only to visitors outside Korea.</li></ul>
<h2 id="sponsored">Sponsored and partner posts</h2>
<ul><li>A sponsored post is an advertisement by a licensed clinic, paid at a flat fee. A partner post is the same, produced free of
charge during a pilot of up to six months.</li>
<li>Both are labeled as advertisements at the top, the clinic approves the final text, and links to the clinic are marked as
sponsored. The same accuracy rules and Korean medical-advertising rules apply.</li>
<li>Sponsored posts never appear in the "Keep reading" links of independent guides, and clinics cannot pay to appear in or
influence an independent guide.</li></ul>
<h2 id="affiliate">Affiliate links</h2>
<ul><li>Some skincare guides end with links to buy the products at Olive Young. Links to Olive Young Global are affiliate links: we
earn a commission if you buy through them.</li>
<li>Visitors in the US are sent to Olive Young US instead, where we currently earn no commission.</li>
<li>Products are chosen by the criteria stated in each guide, such as ingredients and sun-protection ratings, not by commission.
Each such guide says so at the top and right above the links, and its card is marked "Affiliate links".</li>
<li>We never take affiliate commissions or other payments from clinics for independent guides.</li></ul>
{booking}
<h2 id="money">How the site is funded</h2>
<p>Income comes only from the labeled sponsored posts, clinic ad cards and affiliate links described above. Clinic advertising is
flat-fee only — never per click, booking or patient.</p>
{funding_html(posts)}
<p>Questions or corrections: {contact}.</p>"""
    return page(cfg, f"Editorial and advertising policy — {cfg['name']}", f'<div class="page">{body}</div>', path=POLICY_PATH,
                description=f"How {cfg['name']} makes its guides, how clinic lists work and every way the site earns money.")


def render_llms_txt(cfg: dict, posts: list[dict]) -> str:
    base = base_url(cfg)
    lines = [f"# {cfg['name']}", "", f"> {cfg['description']}", "",
             "Every fact in our guides links to its source. Independent guides never name or rank clinics; "
             "sponsored posts are labeled advertisements. Information only — not medical advice.", "", "## Guides"]
    for p in posts:
        blog = p["draft"]["blog"]
        tag = " (sponsored)" if p["draft"].get("sponsor") else ""
        lines.append(f"- [{blog.get('title', '')}]({base}/{p['slug']}/){tag}: {blog.get('meta_description', '')} "
                     f"([markdown]({base}/{p['slug']}/index.md))")
    if pages := site_links.treatment_pages(posts):
        lines += ["", "## Guides by treatment"] + [f"- [{site_links.treatment_name(k)}]({base}/treatments/{site_links.treatment_slug(k)}/): "
                                                  f"{len(v)} guides" for k, v in pages.items()]
    if cfg.get("data_page"):
        lines += ["", "## Data", f"- [Dermatology institutions in Korea by region]({base}/data/): counts by province and district from Korean public health insurance data "
                              f"([CSV]({base}/data/{DATA_CSV}))"]
        lines += [f"- [{n['title']}]({base}/data/notes/{n['id']}/): {n['description']}" for n in importlib.import_module("pipeline.data_notes").published()]
    if trend_editions := naver_trends.site_editions(cfg):
        lines += ["", "## Korea treatment search trends",
                  f"- [Monthly ranking, {naver_trends.month_label(trend_editions[0]['month'])}]({base}/{naver_trends.PATH}/): "
                  f"{len(trend_editions[0]['items'])} skin treatments by search interest on NAVER in Korea (relative index, not procedure counts)"]
    if cfg.get("clinic_contacts") and (listed := len(clinic_contacts.public()["list"])):
        lines += ["", "## Clinic registry",
                  f"- [Dermatology and aesthetic clinics registered for international patients]({base}{CLINICS_PATH}): {listed} clinics "
                  "from Korea's official Medical Korea registry, alphabetical, with the booking or contact channels each clinic "
                  "publishes itself (not a recommendation)"]
    lines += ["", "## About", f"- [About]({base}/about/)", f"- [Editorial and advertising policy]({base}{POLICY_PATH})",
              f"- [All guides as one Markdown file]({base}/llms-full.txt)"]
    return "\n".join(lines) + "\n"


def render_post_md(cfg: dict, post: dict, aff_urls: dict[str, str] | None = None) -> str:
    """AI 가 읽기 쉬운 글 원문 (2026-10-19, `/<slug>/index.md`·llms-full.txt) — [F#] 는 출처 링크로, 병원 공통 정보는 링크 없이."""
    draft = affiliates.retitled(post["draft"], post.get("aff_names"))
    blog = draft["blog"]
    facts = {f["id"]: f for f in draft.get("facts", [])}
    sources: list[str] = []

    def ref(m: re.Match) -> str:
        fact = facts.get(m.group(1))
        if not fact:
            return ""
        if fact.get("kind") == PRACTICE_KIND:
            return " (clinic websites)"
        if fact["url"] not in sources:
            sources.append(fact["url"])
        return f" [{sources.index(fact['url']) + 1}]({fact['url']})"

    body = FACT_REF.sub(ref, collapse_refs(strip_leading_h1(blog.get("markdown", "")), draft.get("facts", [])).replace("<", "&lt;"))
    s = draft.get("sponsor")
    head = [f"# {blog.get('title', '')}", ""]
    if s:
        head += [f"> {sponsors.label(s)} — this is an advertisement by {s['name_en']}.", ""]
    head += [f"Source: {base_url(cfg)}/{post['slug']}/ · Published {post['date'][:10]}"
             + (f" · Updated {post['modified'][:10]}" if post.get("modified", "")[:10] > post["date"][:10] else ""), ""]
    if blog.get("meta_description"):
        head += [f"_{blog['meta_description']}_", ""]
    if (items := affiliates.products(draft) if affiliates.applies(draft) and not s else []) and affiliates.settings():
        head += [f"> Affiliate disclosure: {affiliates.DISCLOSURE_TOP}", ""]
    tail = ["", "## Sources"] + [f"{i}. {u}" for i, u in enumerate(sources, 1)] if sources else []
    if items := affiliates.buyable(items, aff_urls):
        buy = ["", "## Where to buy online", "", f"_{affiliates.DISCLOSURE_LINKS}_", ""]
        buy += [f"- [{i['name']}]({(aff_urls or {}).get(i['id']) or affiliates.global_url(i['id'])})" for i in items]
        buy += ["", "Olive Young Global does not ship to the United States; US readers are sent to Olive Young US."]
        tail = buy + tail
    if trend_md := naver_trends.post_md(post, post.get("trend"), base_url(cfg)):
        tail = ["", trend_md.rstrip()] + tail
    return "\n".join(head) + "\n" + body.strip() + "\n" + "\n".join(tail) + "\n"


def render_llms_full(cfg: dict, posts: list[dict]) -> str:
    parts = [f"# {cfg['name']} — all guides", "", f"> {cfg['description']}", "",
             "Information only — not medical advice. Every medical statement links to its source.", ""]
    for p in posts:
        parts += ["---", "", render_post_md(cfg, p, p.get("aff_urls"))]
    return "\n".join(parts)


DATA_LICENSE = "https://creativecommons.org/licenses/by/4.0/"
DATA_CSV = "korea-dermatology-institutions.csv"
HIRA_SOURCE = "https://www.data.go.kr/data/15001698/openapi.do"
DATA_TOP = 25


def data_ready(cfg: dict) -> dict | None:
    """공개 데이터 페이지에 쓸 데이터. data_page 를 켜기 전(심평원 이용 조건 확인 전)에는 만들지 않는다."""
    if not cfg.get("data_page"):
        return None
    data = importlib.import_module("pipeline.dataset").load()
    if not data:
        log.warning("data_page 가 켜져 있지만 데이터가 없습니다 — python -m pipeline.dataset refresh")
    return data


def render_data(cfg: dict, data: dict) -> str:
    """지역 단위 합산 숫자만. 병원명·주소·순위 추천은 넣지 않는다."""
    esc = html.escape
    rows = importlib.import_module("pipeline.dataset").english_rows(data)
    totals, as_of = data["totals"], data["as_of"]
    base = base_url(cfg)
    title = "Dermatology Institutions in Korea by Region"
    summary = (f"As of {as_of}, Korea's public health insurance data lists {totals['total']:,} medical institutions offering a "
               f"dermatology department, of which {totals['named_dermatology']:,} have \"dermatology\" (피부과) in their name.")
    region_rows = "".join(f"<tr><td>{esc(r['province'])}</td><td>{esc(r['district'])}</td><td>{r['institutions_with_dermatology']:,}</td>"
                          f"<td>{r['named_dermatology']:,}</td></tr>" for r in rows[:DATA_TOP])
    place_rows = "".join(f"<tr><td>{esc(str(a['name']))}</td><td>{a['institutions']:,}</td><td>{a['radius_m']} m</td><td>{esc(a['as_of'])}</td></tr>"
                         for a in data["attractions"])
    places = (f"<h2>Near popular places in Seoul and beyond</h2><p>Institutions with a dermatology department within the radius of each place.</p>"
              f"<div class=\"tscroll\"><table><thead><tr><th>Place</th><th>Institutions</th><th>Radius</th><th>As of</th></tr></thead><tbody>{place_rows}</tbody></table></div>") if place_rows else ""
    notes = importlib.import_module("pipeline.data_notes").published()
    notes_block = ("<h2>Data notes</h2><ul>" + "".join(f'<li><a href="/data/notes/{esc(n["id"])}/">{esc(n["title"])}</a></li>' for n in notes) + "</ul>") if notes else ""
    body = f"""<div class="page"><h1>{esc(title)}</h1><p>{esc(summary)}</p>
<p><a href="/data/{DATA_CSV}">Download all {len(rows)} regions as CSV</a></p>
{notes_block}
<h2>Regions with the most institutions</h2>
<div class="tscroll"><table><thead><tr><th>Province</th><th>District</th><th>With dermatology department</th><th>"Dermatology" in name</th></tr></thead><tbody>{region_rows}</tbody></table></div>
{places}
<h2>How to read these numbers</h2>
<ul><li><strong>These are not counts of dermatologists or specialist clinics.</strong> The main number counts every institution that lists a dermatology department, including many general clinics.</li>
<li>The "in name" column is a name match only. We did not count board-certified specialists.</li>
<li>A higher number does not mean better care. We do not rank, recommend or evaluate institutions, and this file contains no institution names.</li></ul>
<h2>Source and license</h2>
<p>Source: <a href="{HIRA_SOURCE}" rel="noopener">Health Insurance Review &amp; Assessment Service (HIRA), hospital information service</a>, Korea Open Government License Type 1. Retrieved {esc(as_of)}, aggregated by {esc(cfg['name'])}. Attraction radius counts are refreshed separately and carry their own dates.</p>
<p>Our aggregated tables are available under <a href="{DATA_LICENSE}" rel="noopener">CC BY 4.0</a>. Please credit {esc(cfg['name'])} and HIRA.</p></div>"""
    jsonld = [{"@context": "https://schema.org", "@type": "Dataset", "name": title, "description": summary, "url": f"{base}/data/",
               "license": DATA_LICENSE, "dateModified": as_of, "isBasedOn": HIRA_SOURCE, "spatialCoverage": "South Korea",
               "creator": {"@type": "Organization", "name": cfg["name"], "url": f"{base}/"},
               "distribution": [{"@type": "DataDownload", "encodingFormat": "text/csv", "contentUrl": f"{base}/data/{DATA_CSV}"}]}]
    return page(cfg, f"{title} — {cfg['name']}", body, path="/data/", description=summary, jsonld=jsonld)


def render_note(cfg: dict, note: dict) -> str:
    """승인된 데이터 글. 표·출처·라이선스는 코드가 붙인다. 원시 HTML 은 지운다."""
    esc = html.escape
    base = base_url(cfg)
    table = note["table"]
    head = "".join(f"<th>{esc(c)}</th>" for c in table[0])
    rows = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in table[1:])
    chart = f'<p><img src="/data/notes/{esc(note["id"])}/chart.png" alt="{esc(note["title"])}" style="max-width:100%;height:auto"></p>' if note.get("has_chart") else ""
    text = render_markdown(re.sub(r"<[^>]*>", "", note["markdown"]))
    body = f"""<div class="page"><h1>{esc(note["title"])}</h1>{text}{chart}
<div class="tscroll"><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>
<h2>Source and limits</h2>
<p>Source: <a href="{HIRA_SOURCE}" rel="noopener">Health Insurance Review &amp; Assessment Service (HIRA), hospital information service</a>, Korea Open Government License Type 1. Retrieved {esc(note["as_of"])}, aggregated by {esc(cfg["name"])}.</p>
<p>The count covers institutions that list a dermatology department. It is not a count of dermatologists or specialist clinics, and it does not rank or recommend any institution.</p>
<p><a href="/data/">All data and CSV download</a>. Our aggregated tables are available under <a href="{DATA_LICENSE}" rel="noopener">CC BY 4.0</a>.</p></div>"""
    jsonld = [{"@context": "https://schema.org", "@type": "Article", "headline": note["title"], "description": note["description"],
               "url": f"{base}/data/notes/{note['id']}/", "dateModified": note["as_of"], "isBasedOn": HIRA_SOURCE,
               "author": {"@type": "Organization", "name": cfg["name"], "url": f"{base}/"}}]
    return page(cfg, f"{note['title']} — {cfg['name']}", body, path=f"/data/notes/{note['id']}/", description=note["description"], jsonld=jsonld)


def render_sitemap(cfg: dict, posts: list[dict]) -> str:
    base = base_url(cfg)
    urls = [("/", posts[0]["date"] if posts else ""), ("/about/", ""), (POLICY_PATH, ""), ("/privacy/", "")]
    if cfg.get("data_page"):
        urls.append(("/data/", ""))
        urls += [(f"/data/notes/{n['id']}/", n["as_of"]) for n in importlib.import_module("pipeline.data_notes").published()]
    pages = site_links.treatment_pages(posts)
    if pages:
        urls.append(("/treatments/", max(v[0]["date"] for v in pages.values())))
        urls += [(f"/treatments/{site_links.treatment_slug(k)}/", v[0]["date"]) for k, v in pages.items()]
    trend_editions = naver_trends.site_editions(cfg)
    urls += [(naver_trends.edition_path(e, trend_editions[0]), e["fetched_at"]) for e in trend_editions]
    if cfg.get("clinic_contacts") and clinic_contacts.public()["list"]:
        urls.append((CLINICS_PATH, ""))
    urls += [(f"/{p['slug']}/", p["date"]) for p in posts]
    items = "".join(f"<url><loc>{base}{u}</loc>" + (f"<lastmod>{d[:10]}</lastmod>" if d else "") + "</url>" for u, d in urls)
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>\n'


def render_rss(cfg: dict, posts: list[dict]) -> str:
    base = base_url(cfg)
    esc = html.escape
    items = "".join(
        f"<item><title>{esc(p['draft']['blog'].get('title', ''))}</title><link>{base}/{p['slug']}/</link>"
        f"<guid>{base}/{p['slug']}/</guid><description>{esc(p['draft']['blog'].get('meta_description', ''))}</description>"
        f"<pubDate>{esc(_rfc822(p['date']))}</pubDate></item>" for p in posts[:50])
    return (f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>{esc(cfg["name"])}</title>'
            f"<link>{base}/</link><description>{esc(cfg['description'])}</description>{items}</channel></rss>\n")


def _rfc822(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    except ValueError:
        return ""


def render_robots(cfg: dict) -> str:
    # AI 검색·학습 크롤러를 막지 않는다 — AI 답변에 인용되는 것이 이 사이트의 목적
    sitemap = f"\nSitemap: {base_url(cfg)}/sitemap.xml" if cfg["domain"] else ""
    ai = "".join(f"User-agent: {ua}\nAllow: /\n\n" for ua in AI_CRAWLERS)
    blocked = "".join(f"User-agent: {ua}\nDisallow: /\n\n" for ua in BLOCKED_CRAWLERS)
    blocked = f"# Bulk scrapers with no search or citation use\n{blocked}" if blocked else ""
    return (f"# AI search and assistant crawlers are welcome — being cited in AI answers is the point of this site\n{ai}"
            f"{blocked}User-agent: *\nAllow: /\n{sitemap}\n")


AI_CRAWLERS = ("OAI-SearchBot", "ChatGPT-User", "GPTBot", "PerplexityBot", "Perplexity-User", "ClaudeBot", "Claude-User",
               "Claude-SearchBot", "Google-Extended", "Applebot-Extended", "Bingbot", "Bytespider")
# 2026-11-20 Bytespider 허용 — 바이트댄스 검색 색인(터우탸오, 더우바오·Dola 답변이 쓴다는 업계 설명). 학습용 GPTBot 도 이미 허용 중
BLOCKED_CRAWLERS: tuple[str, ...] = ()


# ---------------- 스폰서 추적 링크 ----------------

def link_meta(post: dict, kind: str) -> dict:
    """추적 링크 → 글 메타데이터 (pipeline.analytics 가 시술·축별로 묶을 때 쓴다)."""
    draft = post["draft"]
    sponsor = draft.get("sponsor") or {}
    return {"kind": kind, "draft_id": draft["id"], "slug": post["slug"], "date": post["date"][:10], "title": draft["blog"].get("title", ""),
            "axis": draft.get("content_type", ""), "keywords": (draft.get("topic") or {}).get("keywords", []),
            "sponsor_id": sponsor.get("id"), "contract": (sponsor.get("contract") or {}).get("type")}


def route_ad_key(draft_id: str, sponsor_id: str) -> str:
    return f"_routead:{draft_id}:{sponsor_id}"


def registry_key(draft_id: str) -> str:
    return f"{REGISTRY_KEY}:{draft_id}"


def load_tracked_links() -> dict[str, dict]:
    """content/site/tracked_links.json — {키: {url, code, kind, draft_id, title, axis, keywords, ...}}.
    키: 스폰서 글은 draft_id, 중립 글의 등록기관 링크는 "_registry:<draft_id>". 예전 형식(키 → URL 문자열)도 읽는다."""
    path = content_dir() / "site" / "tracked_links.json"
    raw = load_json(path) if path.exists() else {}
    return {k: (v if isinstance(v, dict) else {"url": v}) for k, v in raw.items()}


def _clinic_links(post: dict, mapping: dict[str, dict], title: str) -> bool:
    """주변 병원 목록의 병원 사이트마다 추적 링크 (https 사이트만 — 추적기가 https 만 받는다, 나머지는 바로 연결).
    병원별로 기록하지만 리포트·영업 자료에는 지역·시술 단위 합산으로만 쓴다 (pipeline.analytics)."""
    changed = False
    draft = post["draft"]
    for stop in clinics.directory(_post_text(draft)):
        for c in stop["clinics"]:
            site = clinics.website(c)
            key = clinic_link_key(draft["id"], clinics.clinic_id(c))
            if not site.startswith("https://") or key in mapping:
                continue
            try:
                link = tracker.add_link(None, site, f"clinic list: {title}"[:120])
            except tracker.TrackerError as e:
                log.warning("병원 목록 링크 추적 생성 실패 (바로 연결): %s — %s", c["name"], e)
                continue
            mapping[key] = {"url": f"{link['url']}?s=blog", "code": link["code"], **link_meta(post, "clinic"),
                            "placement": "clinic_dir", "attraction": stop["attraction"], "clinic": c["name"]}
            changed = True
    return changed


def _affiliate_links(post: dict, mapping: dict[str, dict], title: str) -> bool:
    """화장품 글의 올리브영 구매 링크마다 추적 링크 — 미국 방문자는 추적기가 US 몰로 보낸다 (target_us)."""
    draft = post["draft"]
    cfg = affiliates.settings()
    if not cfg or not affiliates.applies(draft):
        return False
    changed = False
    for item in affiliates.products(draft):
        key = affiliates.link_key(draft["id"], item["id"])
        if key in mapping:
            continue
        state = affiliates.product_status(item["id"])  # 링크를 만들 때 한 번: 사라진 제품은 구매 링크에서 뺀다
        if state["status"] == "gone":
            log.warning("올리브영에서 사라진 제품 — 구매 링크 없음: %s (%s)", item["name"], item["id"])
            mapping[key] = {"url": "", **link_meta(post, "affiliate"), "placement": "buy", "product": item["id"],
                            "product_name": item["name"], "gone": True}
            changed = True
            continue
        name = state.get("name") or item["name"]  # 몰에서 읽은 실제 제품명 (출처 제목이 틀릴 수 있다)
        try:
            link = tracker.add_link(None, affiliates.global_url(item["id"], cfg), f"oliveyoung: {name}"[:120],
                                    target_us=affiliates.us_target(item["id"], cfg))
        except tracker.TrackerError as e:
            log.warning("올리브영 링크 추적 생성 실패 (바로 연결): %s — %s", item["name"], e)
            continue
        mapping[key] = {"url": f"{link['url']}?s=blog", "code": link["code"], **link_meta(post, "affiliate"),
                        "placement": "buy", "product": item["id"], "product_name": name}
        changed = True
    return changed


def _contact_links(mapping: dict[str, dict]) -> bool:
    """등록 기관 공식 채널마다 추적 링크 (https 만 — tel·mailto 는 바로). 채널 종류·지역만 남기고 병원 이름은 넣지 않는다
    (병원별 영업 자료 clinic_clicks 에 들어가지 않는다 — 기획서 docs/clinic-contact-links-plan.md 2장 4).
    채널 주소가 바뀌면 새 링크를 만든다."""
    changed, made = False, 0
    for x in clinic_contacts.public()["list"]:
        for c in x["channels"]:
            key = f"{CONTACT_KEY}:{x['no']}:{c['type']}"
            if not c["url"].startswith("https://") or (mapping.get(key) or {}).get("target") == c["url"]:
                continue
            if made >= CONTACT_LINKS_PER_BUILD:
                return changed
            try:
                link = tracker.add_link(None, c["url"], f"contact: {c['type']} · {x['region']}"[:120])
            except tracker.TrackerError as e:
                log.warning("등록 기관 채널 추적 링크 생성 실패 (바로 연결): %s", e)
                return changed
            mapping[key] = {"url": f"{link['url']}?s=blog", "code": link["code"], "kind": "clinic_contact", "target": c["url"],
                            "channel": c["type"], "role": c["role"], "region": x["region"], "placement": "clinic_contact"}
            made += 1
            changed = True
    return changed


def tracked_links(posts: list[dict], cfg: dict | None = None) -> dict[str, dict]:
    """글별 추적 링크 (?s=blog): 스폰서 글 → 병원 공식 사이트, 중립 시술·여행 글 → 등록기관 목록 (글마다 따로 세서
    어떤 글·시술이 병원 찾기로 이어졌는지 본다). 추적기 미설정이면 기존 목록만 — 링크는 원래 주소로 나간다."""
    mapping = load_tracked_links()
    if not tracker.configured():
        return mapping
    changed = False
    for p in posts:
        draft = p["draft"]
        title = draft["blog"].get("title", "")
        changed |= _affiliate_links(p, mapping, title)
        if draft.get("sponsor"):
            key, kind, sponsor_id, target, label = draft["id"], "sponsor", draft["sponsor"]["id"], None, f"blog: {title}"
        elif draft.get("content_type") in REGISTRY_AXES:
            key, kind, sponsor_id, target, label = registry_key(draft["id"]), "registry", None, REGISTRY_URL, f"registry: {title}"
        else:
            continue
        ad = route_ad_sponsor(p)
        if ad and route_ad_key(draft["id"], ad["id"]) not in mapping:  # 코스 광고 카드 → 광고주 공식 사이트 (글·광고주별로 센다)
            link = tracker.add_link(ad["id"], None, f"route ad: {title}"[:120])
            mapping[route_ad_key(draft["id"], ad["id"])] = {
                "url": f"{link['url']}?s=blog", "code": link["code"], **link_meta(p, "sponsor"),
                "sponsor_id": ad["id"], "contract": ad["contract"]["type"], "placement": "route_ad"}
            changed = True
        if not draft.get("sponsor") and draft.get("content_type") in CLINIC_LIST_AXES:
            changed |= _clinic_links(p, mapping, title)
        if key in mapping:
            if "kind" not in mapping[key]:  # 예전 형식 → 메타데이터 보강 (링크는 그대로)
                mapping[key] = {**mapping[key], **link_meta(p, kind)}
                changed = True
            continue
        link = tracker.add_link(sponsor_id, target, label[:120])
        mapping[key] = {"url": f"{link['url']}?s=blog", "code": link["code"], **link_meta(p, kind)}
        changed = True
    if (cfg or config()).get("clinic_contacts"):
        changed |= _contact_links(mapping)
    if changed:
        save_json(content_dir() / "site" / "tracked_links.json", mapping)
    return mapping


# ---------------- 빌드·배포 ----------------

def build(out: Path | None = None) -> dict:
    cfg = config()
    out = out or dist_dir()
    posts = collect_posts()
    changed = track_modified(posts)
    links = tracked_links(posts, cfg)
    contact_urls = {k[len(CONTACT_KEY) + 1:]: v["url"] for k, v in links.items() if k.startswith(CONTACT_KEY + ":")}
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    def write(rel: str, text: str) -> None:
        f = out / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")

    og.icons(out)
    static = ROOT / "site" / "static"  # 저장소에 둔 고정 파일 (첫 화면 브랜드 사진, 직접 제공하는 글꼴)
    if static.is_dir():
        shutil.copytree(static, out, dirs_exist_ok=True)
        if (static / "img" / "brand-hero.jpg").exists():
            cfg = {**cfg, "_hero_image": "/img/brand-hero.jpg"}
    for p in posts:  # 글 안의 설명 그림 (pipeline/figures.py — 게시 전 글에만 만든다)
        p["figures"] = copy_figures(p, out)
    for slug, image in site_images.build_images(posts, out).items():  # 글마다 대표 사진 (없으면 브랜드 색)
        next(p for p in posts if p["slug"] == slug)["image"] = image
    if og.available():  # 링크 미리보기 카드 이미지 (글마다 + 기본)
        cfg = {**cfg, "_og_images": True}
        og.card(cfg["tagline"], cfg["name"], cfg.get("domain") or "", out / "og" / "default.png")
        for p in posts:
            s = p["draft"].get("sponsor")
            og.card(p["draft"]["blog"].get("title", ""), cfg["name"], cfg.get("domain") or cfg["tagline"],
                    out / "og" / f"{p['slug']}.png", ad_label=f"{sponsors.label(s)} · Ad" if s else "")
    else:
        log.warning("Pillow 가 없어 공유 이미지(og:image)를 만들지 않았습니다 (pip install -r requirements.txt)")

    pages = site_links.treatment_pages(posts)  # 시술별 목록 (2026-11-10)
    if pages:
        cfg = {**cfg, "_treatments": [(k, site_links.short_name(k)) for k in pages]}
    trend_editions = naver_trends.site_editions(cfg)  # 한국 시술 검색 관심도 (2026-11-17) — 월간 페이지 + 글 안 문장
    trend_now = naver_trends.current(trend_editions, now_kst().date())
    if trend_editions:
        cfg = {**cfg, "_trends": True}
    for p in posts:
        own = links.get(p["draft"]["id"], {}).get("url")
        registry = (links.get(registry_key(p["draft"]["id"])) or links.get(REGISTRY_KEY) or {}).get("url")
        ad = route_ad_sponsor(p)
        # NAVER API HUB 약관 7.3④ (API 결과화면과 함께 광고 노출 금지): 코스 광고 카드·제휴 링크가 있는 글엔 검색 관심도 문장을 안 넣는다
        p["trend"] = None if ad or site_links.has_affiliate(p) else trend_now
        ad_url = (links.get(route_ad_key(p["draft"]["id"], ad["id"])) or {}).get("url") if ad else None
        prefix = clinic_link_key(p["draft"]["id"], "")
        clinic_urls = {k[len(prefix):]: v["url"] for k, v in links.items() if k.startswith(prefix)}
        aff_prefix = affiliates.link_key(p["draft"]["id"], "")
        p["aff_urls"] = {k[len(aff_prefix):]: v.get("url") or "" for k, v in links.items() if k.startswith(aff_prefix)}
        p["aff_names"] = {k[len(aff_prefix):]: v.get("product_name") for k, v in links.items() if k.startswith(aff_prefix) and not v.get("gone")}
        write(f"{p['slug']}/index.html", render_post(cfg, p, own, registry, ad_url, clinic_urls, posts=posts, pages=pages,
                                                     aff_urls=p["aff_urls"], contact_urls=contact_urls))
    write("index.html", render_index(cfg, posts))
    write("about/index.html", render_about(cfg, posts))
    write("policies/index.html", render_policies(cfg, posts))
    write("privacy/index.html", render_privacy(cfg))
    if pages:
        write("treatments/index.html", site_links.render_treatments_index(cfg, pages))
        for key, members in pages.items():
            write(f"treatments/{site_links.treatment_slug(key)}/index.html", site_links.render_treatment(cfg, key, members))
    for e in trend_editions:  # 최신 달 = /trends/, 지난 달 = /trends/<달>/
        rel = naver_trends.edition_path(e, trend_editions[0]).strip("/")
        write(f"{rel}/index.html", naver_trends.render(cfg, e, posts, pages, trend_editions))
    if cfg.get("clinic_contacts") and (registered := clinic_contacts.public())["list"]:  # 등록 기관 지역 찾기 (2026-11-30)
        write("clinics/index.html", render_clinics_page(cfg, registered, contact_urls))
    if waitlist_cfg(cfg):  # 대기 명단 안내·완료 페이지 (검색 제외, sitemap 에 넣지 않음)
        write("waitlist/index.html", render_waitlist(cfg))
        write("waitlist/thanks/index.html", render_waitlist(cfg, thanks=True))
    if data := data_ready(cfg):  # 영어 공개 데이터 세트 (pipeline/dataset.py)
        dataset = importlib.import_module("pipeline.dataset")
        try:
            write("data/index.html", render_data(cfg, data))
            write(f"data/{DATA_CSV}", dataset.to_csv(data))
            notes_mod = importlib.import_module("pipeline.data_notes")
            for note in notes_mod.published():
                write(f"data/notes/{note['id']}/index.html", render_note(cfg, note))
                chart = notes_mod.note_file(note["id"]).with_name("chart.png")
                if chart.exists():
                    shutil.copy(chart, out / "data" / "notes" / note["id"] / "chart.png")
        except dataset.DatasetError as e:  # 새 지역 영문명이 없어도 블로그 배포는 막지 않는다
            log.warning("데이터 페이지 생략: %s", e)
    ig_page = importlib.import_module("pipeline.ig_page")  # 인스타그램 프로필 링크 도착 페이지 (config/reels.yaml landing)
    if ig_page.enabled() and (ig_html := ig_page.render(cfg, posts)):
        write(f"{ig_page.PATH}/index.html", ig_html)
    if cfg.get("partners_page"):  # 병원 대상 안내 — 변호사 확인 후 켠다 (기획서 12-1-1 체크리스트)
        write("partners/index.html", render_partners(cfg))
    write("404.html", page(cfg, f"Not found — {cfg['name']}", '<div class="page"><h1>Page not found</h1><p><a href="/">Back to all guides</a></p></div>',
                           path="/404", noindex=True))
    write("robots.txt", render_robots(cfg))
    if cfg.get("indexnow_key"):  # IndexNow 소유 확인 파일 (Bing 등에 새 글 주소를 바로 알린다)
        write(f"{cfg['indexnow_key']}.txt", cfg["indexnow_key"])
    write("llms.txt", render_llms_txt(cfg, posts))
    write("llms-full.txt", render_llms_full(cfg, posts))
    for p in posts:
        write(f"{p['slug']}/index.md", render_post_md(cfg, p, p.get("aff_urls")))
    write("rss.xml", render_rss(cfg, posts))
    if cfg["domain"]:
        write("sitemap.xml", render_sitemap(cfg, posts))
    else:
        log.warning("config/site.yaml domain 이 비어 있어 sitemap·canonical 을 만들지 않았습니다")
    digest = hashlib.sha256()
    for f in sorted(out.rglob("*")):
        if f.is_file():
            digest.update(str(f.relative_to(out)).encode() + f.read_bytes())
    return {"posts": len(posts), "sponsored": sum(1 for p in posts if p["draft"].get("sponsor")),
            "slugs": [p["slug"] for p in posts], "hash": digest.hexdigest(), "changed": changed}


WORKER_COMPAT_DATE = "2026-10-01"
INDEXNOW_API = "https://api.indexnow.org/indexnow"  # Bing·Yandex·Naver 등이 공유 (ChatGPT 검색·Copilot 은 Bing 색인을 쓴다)


def indexnow(cfg: dict, urls: list[str]) -> str:
    """새 글·바뀐 글 주소를 IndexNow 로 알린다. 실패해도 배포는 그대로 (다음 크롤에서 sitemap 으로 잡힌다)."""
    key = cfg.get("indexnow_key")
    if not (key and cfg["domain"] and urls):
        return ""
    body = json.dumps({"host": cfg["domain"], "key": key, "keyLocation": f"https://{cfg['domain']}/{key}.txt",
                       "urlList": urls[:10000]}).encode()
    req = urllib.request.Request(INDEXNOW_API, data=body, method="POST",
                                 headers={"content-type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return f"🔎 IndexNow: 주소 {len(urls)}개 알림 ({resp.status})"
    except (urllib.error.URLError, OSError) as e:
        log.warning("IndexNow 실패 (배포는 완료): %s", e)
        return ""


def deploy() -> str:
    """바뀐 게 있을 때만 배포하고 텔레그램용 요약을 돌려준다 (없으면 빈 문자열)."""
    result = build()
    state = load_json(state_file()) if state_file().exists() else {}
    if state.get("hash") == result["hash"]:
        return ""
    cfg = config()
    # Workers 정적 자산으로 배포 (2026-10: wrangler 4.x 는 Pages 배포를 Workers 로 넘기고 Pages 프로젝트 생성을 막는다).
    # 인증은 .env 의 CLOUDFLARE_API_TOKEN(권한: Workers Scripts Edit)·CLOUDFLARE_ACCOUNT_ID. 도메인은 대시보드에서 연결.
    # Windows 의 npx 는 npx.cmd 라 전체 경로로 넘겨야 실행된다
    cmd = [shutil.which("npx") or "npx", "--yes", "wrangler", "deploy", "--name", cfg["cloudflare_project"],
           "--assets", str(dist_dir()), "--compatibility-date", WORKER_COMPAT_DATE]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=600, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"wrangler deploy 실패: {(proc.stderr or proc.stdout)[-500:]}")
    new = [s for s in result["slugs"] if s not in state.get("slugs", [])]
    base = base_url(cfg) or f"https://{cfg['cloudflare_project']}.workers.dev"
    # 처음 한 번은 전체, 이후엔 새 글·내용이 바뀐 글 + 첫 화면
    ping = result["slugs"] if not state.get("indexnow") else [*new, *(s for s in result["changed"] if s not in new)]
    pinged = indexnow(cfg, [f"{base}/{s}/" for s in ping] + ([f"{base}/"] if ping else []))
    save_json(state_file(), {"hash": result["hash"], "slugs": result["slugs"], "deployed_at": datetime.now(timezone.utc).isoformat(),
                             "indexnow": bool(state.get("indexnow") or pinged)})
    changed_posts = [s for s in result["changed"] if s not in new]
    if not (new or changed_posts):   # 글이 그대로면 알리지 않는다 (2026-12-08) — 배포는 하되 하루 몇 번씩 가던 빈 알림을 없앤다
        log.info("배포 완료 (글 변화 없음): 글 %d개", result["posts"])
        return ""
    lines = [f"🌐 블로그 업데이트: 글 {result['posts']}개 (스폰서 {result['sponsored']})"]
    lines += [f"- 새 글: {base}/{s}/" for s in new]
    lines += [f"- 수정: {base}/{s}/" for s in changed_posts]
    message = "\n".join(lines + ([pinged] if pinged else []))
    log.info("배포 완료: %s", message.replace("\n", " | "))  # 텔레그램으로만 가던 성공 내역도 site.log 에 남긴다
    return message


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="블로그 정적 사이트")
    parser.add_argument("cmd", choices=["build", "deploy", "schedule"])
    args = parser.parse_args(argv)
    if args.cmd == "schedule":
        print(schedule_message())
        return 0
    if args.cmd == "build":
        r = build()
        print(f"{dist_dir()}: 글 {r['posts']}개 (스폰서 {r['sponsored']})")
        return 0
    message = deploy()
    if message:
        print(message)
    return 0


if __name__ == "__main__":
    run_cli("site", main)
