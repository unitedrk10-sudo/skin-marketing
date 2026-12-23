"""1. 주간 주제 선정 — Hermes 크론 (월 09:00, 에이전트 모드).

추천 순서는 수요 점수(pipeline.demand: 시술·관광지별 영어권 관심도 사전값 + 우리 블로그 조회수·링크 클릭) 기준.
Gemini 검색 연동으로 주제 후보를 조사해 content/topics/<주차>.json 에 저장하고,
텔레그램으로 보낼 메시지를 stdout 에 출력한다. 사람이 번호를 고르면 02_draft 를 실행한다.

    python -m pipeline.01_topics [--week 2026-W40] [--count 6]
    python -m pipeline.01_topics --from-seed 6     # config/seed_topics.yaml + 주제 은행에서 안 쓴 주제를 수요 점수 순으로
    python -m pipeline.01_topics --refill          # 주제 은행 채우기 (월 1회 크론): 유형마다 안 쓴 주제가 BANK_TARGET 개가 되게 Gemini 조사
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
from collections import Counter
from datetime import date, datetime, timedelta

from pipeline import demand, llm, trends
from pipeline.common import (
    STATES,
    content_dir,
    draft_dirs,
    find_draft,
    get_logger,
    iso_week,
    load_draft,
    load_json,
    load_yaml,
    now_iso,
    prompt,
    run_cli,
    save_json,
)

log = get_logger("01_topics")
RECENT_LIMIT = 60
WAVE_BONUS = {1: 0.3, 2: 0.1}   # seed 의 wave(시의성·기초 주제)는 가산점으로만 — 순서는 수요 점수가 정한다
PIN_BONUS = 10                  # seed 의 week: <주차> = 운영자가 그 주 후보로 지정 (2026-11-21) — 유형 쿼터 안에서 맨 앞
MAX_PER_FOCUS = 2               # 한 주에 같은 시술·관광지 주제는 최대 2개 (다양성)
# 한 원출처가 질문 전체에 이미 답하는 주제는 뒤로 (2026-11-20 — AI 답변은 그런 질문에 원출처를 직접 인용하고 우리 글을 건너뛴다)
ANSWERED_PENALTY = 0.3
EXTRA_CANDIDATES = 4            # Gemini 에게 더 받아 두고 쿼터(config/channels.yaml topic_quota)대로 고른다
# 주제 은행 (2026-11-27): seed 가 바닥난 유형은 Gemini 조사로 채워 content/topics/bank/ 에 쌓는다 (운영 데이터 — config 는 git 이라 안 건드림)
BANK_TARGET = 10                # 월 1회: 유형마다 안 쓴 주제를 이만큼 (주 2개 후보 × 약 5주)
CHECK_CHUNK = 6                 # Claude 교차 검증 한 번에 볼 주제 수 (웹 검색이 길어진다)
EVENT_LEAD_DAYS = 30            # 행사 주제는 시작 30일 전부터 (여행 계획은 미리 한다)
EVENT_MIN_LEFT = 3              # 끝나기 3일 전 주까지만
EVENT_BONUS = 0.2               # 기간 한정 행사는 지금 아니면 못 쓴다 — 조금 앞으로
WEEK_MIN = 2                   # 주간 선정 직전: 유형마다 후보 2개(시술 × 여행은 4개)가 안 되면 그 유형만 바로 조사
# 보충이 실패하면 후보를 보내지 않고 보류 → 워커가 다시 시도해 채워지면 보낸다 (2026-11-29 운영자 결정).
RETRY_MIN = {"limit": 30, "auth": 30, "llm": 30, "setup": 120, "bug": 120}
SEND_ANYWAY_DAYS, SEND_ANYWAY_HOUR = 3, 9  # 게시 주 월요일 3일 전(금) 09시까지 못 고치면 있는 후보로 (주말 검수 일정)


def recent_titles() -> list[str]:
    """이미 다룬 주제 (중복 방지): 과거 주제 후보 + 모든 상태의 초안."""
    titles: list[str] = []
    for f in sorted(content_dir("topics").glob("*.json"), reverse=True)[:8]:
        titles += [t["title"] for t in load_json(f).get("topics", [])]
    for state in STATES[1:]:
        titles += [load_draft(d)["topic"]["title"] for d in draft_dirs(state)]
    return list(dict.fromkeys(titles))[:RECENT_LIMIT]


def validate(topics: list[dict], axes: list[str]) -> list[dict]:
    out = []
    for t in topics:
        if not t.get("title") or not t.get("angle"):
            log.warning("제목·앵글 없는 주제 제외: %s", t)
            continue
        if not t.get("axis"):
            t["axis"] = "procedure"
        if t["axis"] not in axes:  # 다루지 않기로 한 축 (예: 관광지만 다루는 travel_guide)
            log.info("다루지 않는 축 %r 주제 제외: %s", t["axis"], t["title"])
            continue
        t.setdefault("keywords", [])
        t.setdefault("sources", [])
        t["has_price"] = bool(t.get("has_price"))
        t["answered_elsewhere"] = t.get("answered_elsewhere") is True
        out.append(t)
    return out


def bank_path():
    return content_dir("topics") / "bank" / "topic_bank.json"  # 하위 폴더 — 주차 파일(*.json) 목록에 섞이지 않게


def seed_topics() -> list[dict]:
    """config/seed_topics.yaml (사람이 조사) + 주제 은행 (Gemini 가 월 1회 채움)."""
    bank = load_json(bank_path()).get("topics", []) if bank_path().exists() else []
    return (load_yaml("seed_topics.yaml").get("topics") or []) + bank


def week_range(week: str) -> tuple[date, date]:
    year, num = week.split("-W")
    monday = date.fromisocalendar(int(year), int(num), 1)
    return monday, monday + timedelta(days=6)


def offerable(s: dict, week: str) -> bool:
    """은행 주제는 Claude 교차 검증을 통과한 것만, 행사 주제는 그 주가 행사 기간(EVENT_LEAD_DAYS 전부터, 끝나기
    EVENT_MIN_LEFT 일 전까지)에 들 때만 (2026-11-28)."""
    if str(s["id"]).startswith("bank-") and s.get("checked") is not True:
        return False
    ev = s.get("event")
    if not ev:
        return True
    try:
        start, end = date.fromisoformat(ev["start"]), date.fromisoformat(ev["end"])
    except (KeyError, TypeError, ValueError):
        return False
    monday, sunday = week_range(week)
    return monday <= end - timedelta(days=EVENT_MIN_LEFT) and sunday >= start - timedelta(days=EVENT_LEAD_DAYS)


def period(t: dict) -> str:
    ev = t.get("event") or {}
    try:
        return f" 🗓 {ev.get('name', '행사')} {date.fromisoformat(ev['start']):%m/%d}~{date.fromisoformat(ev['end']):%m/%d}"
    except (KeyError, TypeError, ValueError):
        return ""


def next_week() -> str:
    return iso_week(date.today() + timedelta(days=7 - date.today().weekday()))


def unused_by_group(week: str | None = None) -> Counter:
    """유형별로 다음 주에 낼 수 있는 안 쓴 주제 수 (검증 안 된 은행 주제·기간 밖 행사 주제는 빼고 센다)."""
    axes = load_yaml("channels.yaml")["content_axes"]
    used = used_seed_ids()
    week = week or next_week()
    return Counter(group_of(s) for s in seed_topics()
                   if s["id"] not in used and s.get("axis") in axes and offerable(s, week))


def check_bank() -> list[str]:
    """아직 검증 안 된 은행 주제를 Claude(웹 검색)가 교차 검증 — 찾기는 Gemini, 확인은 다른 회사 모델 (2026-11-28).
    keep/fix 는 checked=True (fix 는 고친 앵글·제목), drop 은 checked="drop" (제목은 남겨 같은 주제를 다시 받지 않게).
    행사 주제는 확인된 기간(event)을 붙인다. 검증한 주제 id 목록. 한도·실패면 남은 것은 다음 실행 때."""
    bank = load_json(bank_path()) if bank_path().exists() else {"topics": []}
    todo = [t for t in bank["topics"] if "checked" not in t]
    if not todo:
        return []
    known = recent_titles() + [s["title"] for s in seed_topics() if "checked" in s or not str(s["id"]).startswith("bank-")]
    done = []
    for i in range(0, len(todo), CHECK_CHUNK):
        chunk = todo[i:i + CHECK_CHUNK]
        text = prompt("topic_check", today=date.today().isoformat(), known="\n".join(f"- {k}" for k in known) or "(none)",
                      topics=json.dumps([{k: t.get(k) for k in ("id", "axis", "title", "angle", "why_now", "keywords")}
                                         for t in chunk], ensure_ascii=False, indent=1))
        try:
            data, _ = llm.generate_json("topic_check", text)
        except llm.LLMError as e:
            log.warning("주제 교차 검증 중단 — 남은 %d건은 다음 실행 때: %s", len(todo) - i, e)
            raise  # 검증한 묶음은 저장됨 — 원인을 숨기지 않고 알린다 (주간 선정은 보류·재시도, 2026-11-29)
        verdicts = {str(v.get("id")): v for v in (data.get("topics", []) if isinstance(data, dict) else data) if isinstance(v, dict)}
        for t in chunk:
            v = verdicts.get(t["id"])
            if not v or v.get("verdict") not in ("keep", "fix", "drop"):
                continue
            t["check_reason"] = str(v.get("reason") or "")[:200]
            if v["verdict"] == "drop":
                t["checked"] = "drop"
            else:
                t.update({k: str(v[k]) for k in ("title", "angle", "why_now") if v.get(k)})
                ev = v.get("event")
                if ev:
                    try:
                        start, end = date.fromisoformat(str(ev["start"])), date.fromisoformat(str(ev["end"]))
                        assert start <= end and str(ev.get("source", "")).startswith("http")
                        t["event"] = {"name": str(ev.get("name") or ""), "start": start.isoformat(), "end": end.isoformat(),
                                      "source": str(ev["source"])}
                    except (KeyError, TypeError, ValueError, AssertionError):
                        t["checked"], t["check_reason"] = "drop", "행사 기간 확인 실패"
                        done.append(t["id"])
                        continue
                t["checked"] = True
            done.append(t["id"])
        save_json(bank_path(), bank)
    return done


def refill(target: int) -> list[str]:
    """검증 안 된 은행 주제를 먼저 검증하고, 유형마다 낼 수 있는 주제가 target 개 미만이면 Gemini 로 조사 → Claude
    교차 검증 (빠지는 주제가 있으면 한 번 더). 이번에 조사·검증한 주제 id 목록."""
    ids = check_bank()
    for _ in range(2):
        new = research(target)
        if not new:
            break
        ids += [t["id"] for t in new] + check_bank()
    return list(dict.fromkeys(ids))


def research(target: int) -> list[dict]:
    """유형마다 낼 수 있는 주제가 target 개 미만이면 모자란 만큼 Gemini 로 조사해 주제 은행에 더한다 (검증 전)."""
    have = unused_by_group()
    channels = load_yaml("channels.yaml")
    # 유형마다 target 개, 후보가 그보다 많은 유형(시술 × 여행 4개, 2026-12-24)은 그 후보 수만큼
    need = {name: (axes, k - have[name]) for name, axes, n in quota(int(channels.get("topics_per_week") or 8))
            if have[name] < (k := max(target, n))}
    if not need:
        return []
    known = recent_titles() + [s["title"] for s in seed_topics()]
    text = prompt(
        "topic_research",
        today=date.today().isoformat(),
        week=f"{date.today():%Y-%m} topic bank (topics for the coming weeks)",
        count=str(sum(n for _, n in need.values())),
        quota="\n".join(f"- {', '.join(a)}: {n}" for a, n in need.values()),
        channels=str({k: channels[k] for k in ("audience", "shortform", "blog")}),
        recent_titles="\n".join(f"- {t}" for t in known) or "(none yet)",
        demand=demand.prompt_block(demand.all_scores()),
        followups="(none)",
    )
    data, _ = llm.generate_json("topics", text)
    topics = validate(data.get("topics", []) if isinstance(data, dict) else data,
                      [a for axes, _ in need.values() for a in axes])
    seen = {t.strip().lower() for t in known}
    left = {name: n for name, (_, n) in need.items()}
    bank = load_json(bank_path()) if bank_path().exists() else {"topics": []}
    ids = {s["id"] for s in seed_topics()}
    added = []
    for t in topics:
        g, key = group_of(t), t["title"].strip().lower()
        if left.get(g, 0) <= 0 or key in seen:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", key).strip("-")[:50]
        tid = next(f"bank-{slug}" + (f"-{i}" if i else "") for i in range(100) if f"bank-{slug}" + (f"-{i}" if i else "") not in ids)
        entry = {"id": tid, "wave": 2, "added": date.today().isoformat(),
                 **{k: t[k] for k in ("axis", "title", "angle", "why_now", "keywords", "hook", "has_price",
                                      "answered_elsewhere", "sources") if k in t}}
        bank["topics"].append(entry)
        added.append(entry)
        ids.add(tid)
        seen.add(key)
        left[g] -= 1
    save_json(bank_path(), bank)
    log.info("주제 은행 %d건 추가 (모자란 유형: %s)", len(added), ", ".join(need))
    return added


def bank_message(ids: list[str]) -> str:
    have = unused_by_group()
    counts = " · ".join(f"{GROUP_KO.get(name, name)} {have[name]}" for name, _, _ in quota(8))
    by = {t["id"]: t for t in (load_json(bank_path()).get("topics", []) if bank_path().exists() else [])}
    rows = [by[i] for i in ids if i in by]
    ok = [t for t in rows if t.get("checked") is True]
    bad = [t for t in rows if t.get("checked") == "drop"]
    wait = [t for t in rows if "checked" not in t]
    lines = [f"🗂 주제 은행: 교차 검증 통과 {len(ok)} · 제외 {len(bad)}" + (f" · 검증 대기 {len(wait)}" if wait else "")
             + f" — 다음 주에 낼 수 있는 주제 {counts}"]
    lines += [f"- ✅ [{GROUP_KO.get(group_of(t), t['axis'])}] {t['title']}{period(t)}" for t in ok]
    lines += [f"- ❌ {t['title']} — {t.get('check_reason', '')}" for t in bad]
    lines += [f"- ⏳ {t['title']}" for t in wait]
    return "\n".join(lines)


def used_seed_ids() -> set[str]:
    """초안까지 만든 주제, 또는 두 번 제안했는데 안 고른 주제는 다시 내지 않는다."""
    drafted = {load_draft(d)["topic"].get("seed_id") for state in STATES[1:] for d in draft_dirs(state)}
    offered: dict[str, int] = {}
    for f in content_dir("topics").glob("*.json"):
        for t in load_json(f).get("topics", []):
            if t.get("seed_id"):
                offered[t["seed_id"]] = offered.get(t["seed_id"], 0) + 1
    return {i for i in drafted if i} | {i for i, n in offered.items() if n >= 2}



def annotate(topics: list[dict], tables: dict[str, dict[str, dict]], bonus: dict[int, float] | None = None) -> list[dict]:
    """주제마다 수요 점수·근거를 붙이고 점수 순으로 정렬한다 (bonus: 주제 index → 가산점)."""
    for i, t in enumerate(topics):
        score, focus, why = demand.topic_score(t, tables)
        if t.get("answered_elsewhere"):
            score -= ANSWERED_PENALTY
            why = f"{why} · 원출처가 이미 답함 -{ANSWERED_PENALTY}"
        t["demand"] = {"score": round(score + (bonus or {}).get(i, 0), 3), "focus": focus, "reason": why}
    return sorted(topics, key=lambda t: -t["demand"]["score"])  # 동점은 원래 순서


def quota(count: int) -> list[tuple[str, list[str], int]]:
    """config/channels.yaml topic_quota → [(이름, 축 목록, 개수)]. 합이 count 와 다르면 비율대로 맞춘다."""
    groups = [(name, g["axes"], int(g["count"])) for name, g in (load_yaml("channels.yaml").get("topic_quota") or {}).items()]
    total = sum(n for _, _, n in groups)
    if not groups or total == count:
        return groups
    # 비율대로 나누고 남는 자리는 나머지가 큰 그룹부터, 같으면 앞 그룹부터 (2026-11-26 — 그룹이 4개가 되자 반올림 차이를
    # 첫 그룹에서 빼던 방식은 3개를 고를 때 시술 정보를 0개로 만들었다)
    exact = [n * count / total for _, _, n in groups]
    shares = [int(x) for x in exact]
    for i in sorted(range(len(groups)), key=lambda i: (shares[i] - exact[i], i))[:count - sum(shares)]:
        shares[i] += 1
    return [(name, axes, k) for (name, axes, _), k in zip(groups, shares)]


def pick(topics: list[dict], count: int) -> list[dict]:
    """유형별 쿼터만큼 점수 순으로 고르고(같은 시술·관광지는 MAX_PER_FOCUS 개까지), 모자라면 나머지에서 채운다.
    결과는 수요 점수 순."""
    picked, per = [], Counter()

    def take(pool: list[dict], n: int, limit: bool = True) -> None:
        for t in pool:
            if n <= 0:
                return
            focus = t["demand"]["focus"]
            if t in picked or (limit and per[focus] >= MAX_PER_FOCUS and not focus.endswith(":other")):
                continue
            picked.append(t)
            per[focus] += 1
            n -= 1

    split = {name: int(g.get("events") or 0) for name, g in (load_yaml("channels.yaml").get("topic_quota") or {}).items()}
    for name, axes, n in quota(count):
        pool = [t for t in topics if t.get("axis") in axes]
        if split.get(name):  # 행사 주제 events 개 + 일반 나머지, 한쪽이 모자라면 다른 쪽으로 (2026-12-24 시술 × 여행 주 2편 = 행사 1 + 일반 1)
            start = len(picked)
            take([t for t in pool if t.get("event")], min(split[name], n))
            take([t for t in pool if not t.get("event")], n - (len(picked) - start))
            take(pool, n - (len(picked) - start))
        else:
            take(pool, n)
    take(topics, count - len(picked))                 # 한 유형 후보가 모자라면 다른 유형으로
    take(topics, count - len(picked), limit=False)    # 그래도 모자라면 같은 시술·관광지 제한 없이
    return sorted(picked, key=lambda t: -t["demand"]["score"])


def from_seed(week: str, count: int, tables: dict[str, dict[str, dict]] | None = None) -> dict | None:
    """조사해 둔 초기 주제 목록에서 아직 안 쓴 것을 수요 점수(+wave 가산점) 순으로 꺼낸다. 다 썼으면 None."""
    axes = load_yaml("channels.yaml")["content_axes"]
    seeds = seed_topics()
    used = used_seed_ids()
    fresh = [s for s in seeds if s["id"] not in used and offerable(s, week)]
    if not fresh:
        return None
    candidates = []
    for s in fresh:
        topic = {k: v for k, v in s.items() if k not in ("id", "wave", "week", "added", "checked", "check_reason")}
        topic["sources"] = [x if isinstance(x, dict) else {"url": x, "title": ""} for x in s.get("sources", [])]
        topic["seed_id"] = s["id"]
        candidates.append(topic)
    candidates = validate(candidates, axes)  # 다루지 않는 축은 여기서 빠진다
    tables = tables or demand.all_scores()
    wave = {s["id"]: s.get("wave", 9) for s in fresh}  # 필터 뒤에도 주제에 맞게 붙도록 id 로 찾는다
    pinned = {s["id"] for s in fresh if str(s.get("week", "")) == week}
    bonus = {i: WAVE_BONUS.get(wave[t["seed_id"]], 0) + (PIN_BONUS if t["seed_id"] in pinned else 0)
             + (EVENT_BONUS if t.get("event") else 0) for i, t in enumerate(candidates)}  # 기간 있는 행사는 지금 아니면 못 씀
    ranked = annotate(candidates, tables, bonus)
    for t in ranked:
        if t.get("event"):
            t["demand"]["reason"] += f" · 🗓 기간 한정 +{EVENT_BONUS}"
        if t["seed_id"] in pinned:
            t["demand"]["reason"] += " · 📌 운영자 지정"
            t["demand"]["pinned"] = True
    return {"week": week, "created_at": now_iso(), "model": "seed", "grounding_urls": [],
            "topics": pick(ranked, count)}


def day_slots() -> list[tuple[str, str]]:
    """[(요일 한글, topic_quota 이름)] — site.yaml publish_schedule 의 요일 순서."""
    rule = load_yaml("site.yaml").get("publish_schedule") or {}
    slots = {d.lower()[:3]: str(g) for d, g in (rule.get("slots") or {}).items()}
    return [(DAY_KO.get(d.lower()[:3], d), slots[d.lower()[:3]]) for d in rule.get("days") or [] if d.lower()[:3] in slots]


def group_of(topic: dict) -> str | None:
    return next((name for name, axes, _ in quota(8) if topic.get("axis") in axes), None)


def by_day(topics: list[dict]) -> list[dict]:
    """게시 요일 순으로 묶는다 (유형 안에서는 수요 점수 순) — 번호가 저장 순서라 저장 전에 정렬한다 (2026-11-26).
    요일 칸이 없는 유형은 맨 뒤."""
    order = {g: i for i, (_, g) in enumerate(day_slots())}
    return sorted(topics, key=lambda t: (order.get(group_of(t), len(order)), -t.get("demand", {}).get("score", 0)))


def booked(week: str) -> dict[str, tuple[date, str]]:
    """그 주 게시일에 이미 배정된 글 {요일 한글: (날짜, 제목)} — 앞 주 글이 밀려 온 칸 (2026-12-03 운영자 요청)."""
    f = importlib.import_module("pipeline.site").schedule_file()
    if not f.exists():
        return {}
    start, end = week_range(week)
    out = {}
    for draft_id, slot in load_json(f).items():
        day = date.fromisoformat(slot["date"])
        if start <= day <= end:
            try:
                title = load_draft(find_draft(draft_id)[1]).get("blog", {}).get("title") or draft_id
            except FileNotFoundError:
                title = draft_id
            out[DAY_KO[list(DAY_KO)[day.weekday()]]] = (day, title)
    return out


def telegram_message(week: str, topics: list[dict]) -> str:
    """요일마다 후보 2개 중 하나를 고르는 형식 (2026-11-26). 번호는 저장된 목록 순서 그대로.
    이미 글이 배정된 요일은 그 글을 보여 주고 고르지 않아도 된다고 알린다 (2026-12-03).
    한 유형이 두 요일이면(시술 × 여행 수·목, 2026-12-24) 그 유형에서 빈 요일 수만큼 고른다 — 행사 1 + 일반 1."""
    days: dict[str, list[str]] = {}
    for d, g in day_slots():
        days.setdefault(g, []).append(d)
    filled = booked(week)
    example = []
    for g in dict.fromkeys(group_of(t) for t in topics):
        nums = [n for n, x in enumerate(topics, 1) if group_of(x) == g]
        k = sum(d not in filled for d in days[g]) if g in days else 1
        events = [n for n in nums if topics[n - 1].get("event")]
        general = [n for n in nums if not topics[n - 1].get("event")]
        example += nums[:k] if k == 1 else sorted(list(dict.fromkeys(events[:1] + general[:1] + nums))[:k])
    lines = [f"[{week} 주제 후보 {len(topics)}건] 요일마다 하나씩 번호로 골라주세요 (예: {','.join(map(str, example))})"]
    head = None
    for i, t in enumerate(topics, 1):
        g = group_of(t)
        if g != head:
            head = g
            nums = [n for n, x in enumerate(topics, 1) if group_of(x) == g]
            own = days.get(g, [])
            k = max(sum(d not in filled for d in own), 1)
            label = f"{'·'.join(own)}요일 · {GROUP_KO.get(g, g)}" if own else "요일 칸 없음"
            pick = (f"{' / '.join(map(str, nums))} 중 {'하나' if k == 1 else f'{k}개'}" if len(nums) > 1
                    else f"{nums[0]}번 (후보 1개)")
            if k > 1 and any(topics[n - 1].get("event") for n in nums):
                pick += " — 🗓 행사 1 + 일반 1"
            lines.append(f"\n📅 {label} — {pick}")
            for d in own:
                if d in filled:
                    day, title = filled[d]
                    lines.append(f"   ✅ {day.month}/{day.day} 이미 배정: {title} — 이 요일은 고르지 않아도 됩니다 (고르면 그다음 빈 {d}요일로)")
        price = (" 💲가격" if t["has_price"] else "") + (" 📚원출처 있음" if t.get("answered_elsewhere") else "")
        d = t.get("demand")
        shown = d["score"] - PIN_BONUS if d and d.get("pinned") else (d or {}).get("score", 0)  # 지정 가산점은 순서용 — 수요 표시에선 뺀다
        score = f"\n   └ 📈 수요 {shown:.2f} ({d['reason']})" if d else ""
        lines.append(f"{i}. {t['title']} ({t['axis']}){price}{period(t)}\n   └ {t['angle']}\n   └ 근거: {t.get('why_now', '')}{score}")
    return "\n".join(lines)


DAY_KO = {"mon": "월", "tue": "화", "wed": "수", "thu": "목", "fri": "금", "sat": "토", "sun": "일"}
GROUP_KO = {"info": "시술 정보", "before_you_book": "병원 이용법", "procedure_travel": "시술 × 여행", "skincare": "화장품"}


def schedule_hint() -> str:
    """주제 후보 끝 안내 — 게시 요일·편수는 site.yaml publish_schedule 에서 (2026-11-26 화요일 칸 추가로 주 4편)."""
    days = [d.lower()[:3] for d in ((load_yaml("site.yaml").get("publish_schedule") or {}).get("days") or ["mon", "wed", "fri"])]
    return (f"📅 다음 주 블로그 {'·'.join(DAY_KO.get(d, d) for d in days)} {len(days)}편 — 요일마다 1개씩 {len(days)}개 골라 "
            "주시면 금요일까지 초안이 오고, 주말에 검수하면 요일 칸에 맞춰 올라갑니다.")


def followups_block() -> str:
    """단일 연구 근거 후속 후보 (pipeline/followups.py) — 실패해도 주제 조사는 계속."""
    try:
        fu = importlib.import_module("pipeline.followups")
        fu.scan()
        return fu.prompt_block()
    except Exception as e:  # noqa: BLE001
        log.warning("후속 후보 실패: %s", e)
        return "(none)"


def build(week: str, count: int) -> dict:
    channels = load_yaml("channels.yaml")
    axes = channels["content_axes"]
    recent = recent_titles()
    tables = demand.all_scores()
    asked = count + EXTRA_CANDIDATES  # 쿼터에 맞춰 고를 여유분
    text = prompt(
        "topic_research",
        today=date.today().isoformat(),
        week=week,
        count=str(asked),
        quota="\n".join(f"- {', '.join(a)}: {round(n * asked / count)}+" for _, a, n in quota(count)),
        channels=str({k: channels[k] for k in ("audience", "shortform", "blog")}),
        recent_titles="\n".join(f"- {t}" for t in recent) or "(none yet)",
        demand=demand.prompt_block(tables),
        followups=followups_block(),
    )
    data, result = llm.generate_json("topics", text)
    topics = validate(data.get("topics", []) if isinstance(data, dict) else data, axes)
    if not topics:
        raise llm.LLMError("유효한 주제가 없습니다")
    return {
        "week": week,
        "created_at": now_iso(),
        "model": result.model,
        "grounding_urls": result.grounding_urls,
        "topics": pick(annotate(topics, tables), count),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주간 주제 후보 생성")
    parser.add_argument("--week", default=iso_week())
    parser.add_argument("--next-week", action="store_true",
                        help="다음 주 게시용 (목요일 실행 → 주말 검수 → site.yaml 게시 요일, 2026-10-10)")
    parser.add_argument("--count", type=int, default=load_yaml("channels.yaml").get("topics_per_week", 6))
    parser.add_argument("--from-seed", type=int, metavar="N", help="조사해 둔 주제(seed + 주제 은행) N개 사용")
    parser.add_argument("--refill", action="store_true", help=f"주제 은행 채우기 — 유형마다 안 쓴 주제 {BANK_TARGET}개 (월 1회)")
    parser.add_argument("--retry", action="store_true", help="보충 실패로 보류된 주간 후보를 지금 다시 (원인을 고친 뒤)")
    args = parser.parse_args(argv)
    if args.refill:
        print(bank_message(refill(BANK_TARGET)))
        return 0
    if args.retry:
        had = pending_path().exists()
        msg = retry_message(force=True)
        print(msg or (f"아직 실패 — {load_json(pending_path())['note']}" if had and pending_path().exists() else "보류된 주간 주제 후보 없음"))
        return 0
    if args.next_week:
        today = date.today()
        args.week = iso_week(today + timedelta(days=7 - today.weekday()))  # 다음 월요일의 주

    msg = weekly(args.week, args.count, args.from_seed, args.next_week)
    print(msg)
    return 0


def pending_path():
    return content_dir("topics") / "bank" / "weekly_pending.json"


def refill_problem(e: Exception) -> tuple[str, str]:
    """보충 실패 원인 → (종류, 운영자에게 보낼 설명·할 일)."""
    if isinstance(e, llm.ClaudeAuthExpired):
        return "auth", ("🔑 Claude 로그인 만료 — PC 터미널에서 `claude setup-token` → 받은 토큰을 저장소 .env 의 "
                        "CLAUDE_CODE_OAUTH_TOKEN 에, CLAUDE_TOKEN_EXPIRES 는 1년 뒤 날짜로 (또는 `claude` 실행 후 /login). 로그인되면 30분 안에 다시 채워 보냅니다.")
    if isinstance(e, llm.RateLimited):
        return "limit", f"⏳ 사용량 한도·시간 초과 ({str(e)[:120]}) — 30분마다 다시 시도해 채워지면 보냅니다."
    if isinstance(e, llm.LLMError) and re.search(r"환경변수|찾을 수 없|stage '|provider|모델을 쓸 수 없", str(e)):
        return "setup", f"⚙️ 설정 필요: {str(e)[:200]}\n고치면 2시간 안에 다시 채워 보냅니다 (바로 다시: PC 에서 `python -m pipeline.01_topics --retry`)."
    if isinstance(e, llm.LLMError):
        return "llm", f"⏳ 모델 응답 오류 ({str(e)[:120]}) — 30분 뒤 다시 시도합니다."
    return "bug", (f"🐞 코드 오류 ({type(e).__name__}: {str(e)[:150]}) — 개발 세션(Claude Code)에서 고쳐야 합니다. "
                   "고칠 때까지 2시간마다 다시 시도합니다.")


def weekly(week: str, count: int, seed: int | None, next_week_flag: bool = False, final: bool = False) -> str:
    """주간 주제 후보 메시지. 은행 보충이 실패하면 저장·발송하지 않고 보류(pending)하고 원인·할 일만 알린다 —
    워커(retry_message)가 다시 시도해 채워지면 그때 보낸다. 마감(final)이 지나면 있는 후보로 보내고 원인을 같이 적는다."""
    problem = ""
    if seed:
        try:  # 요일마다 후보 2개 (2026-11-27) — 모자란 유형만 바로 조사
            refill(WEEK_MIN)
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 원인을 알리고 보류
            log.exception("주제 은행 보충 실패")
            kind, note = refill_problem(e)
            if not final:
                old = load_json(pending_path()) if pending_path().exists() else {}
                now = datetime.now()
                save_json(pending_path(), {"week": week, "count": count, "from_seed": seed, "next_week": next_week_flag,
                                           "kind": kind, "note": note, "since": old.get("since") or now_iso(),
                                           "next_try": (now + timedelta(minutes=RETRY_MIN[kind])).isoformat(timespec="minutes")})
                if old.get("kind") == kind:
                    return ""  # 같은 원인은 처음 한 번만 알린다
                return (f"🗂 {week} 주제 후보를 아직 보내지 않았습니다 — 요일마다 후보 2개를 채우는 주제 은행 보충이 실패했습니다.\n{note}\n"
                        f"마감({deadline(week):%m/%d %H시})까지 못 고치면 있는 후보로 보냅니다.")
            problem = f"\n\n⚠️ 주제 은행 보충은 끝내 실패해 있는 후보로 보냈습니다 (일부 요일은 후보 1개일 수 있음): {note}"
    pending_path().unlink(missing_ok=True)

    scan = trends.ensure_fresh()  # 관광지 트렌드 주 1회 스캔 (실패해도 계속)
    # 크론은 --from-seed 6 을 넘긴다 — 칸이 늘면(2026-11-26 화요일 칸) channels.yaml topics_per_week 가 더 크므로 큰 쪽
    data = from_seed(week, max(seed, count)) if seed else None
    if data is None:
        if seed:
            log.info("초기 주제 목록을 모두 써서 Gemini 조사로 전환")
        data = build(week, count)
    data["topics"] = by_day(data["topics"])  # 요일별 묶음 = 텔레그램 번호 순서
    path = content_dir("topics") / f"{week}.json"
    save_json(path, data)
    log.info("주제 %d건 저장: %s", len(data["topics"]), path)
    out = [telegram_message(week, data["topics"])]
    if next_week_flag:
        out.append("\n" + schedule_hint())
    if scan and (scan["attractions"] or scan["emerging"] or scan.get("food")):
        hot = sorted(scan["attractions"].items(), key=lambda x: -x[1]["trend"])[:3]
        names = load_yaml("attractions.yaml").get("attractions") or {}
        line = ", ".join(f"{names.get(a, {}).get('name', a)} {t['trend']}" for a, t in hot)
        new = ", ".join(e["name"] for e in scan["emerging"][:3])
        food = ", ".join(f["name"] for f in scan.get("food", [])[:3])
        out.append(f"🔥 관광지 트렌드: {line or '-'}" + (f" / 신규: {new}" if new else "") + (f" / 🍜 {food}" if food else ""))
    return "\n".join(out) + problem


def deadline(week: str) -> datetime:
    monday, _ = week_range(week)
    return datetime.combine(monday - timedelta(days=SEND_ANYWAY_DAYS), datetime.min.time()).replace(hour=SEND_ANYWAY_HOUR)


def retry_message(force: bool = False, now: datetime | None = None) -> str:
    """워커가 매 실행 부른다: 보류된 주간 후보가 있고 다시 시도할 때가 됐으면 다시 채워 보낸다 (마감 뒤엔 있는 후보로)."""
    if not pending_path().exists():
        return ""
    p, now = load_json(pending_path()), now or datetime.now()
    if not force and now < datetime.fromisoformat(p["next_try"]):
        return ""
    return weekly(p["week"], p["count"], p["from_seed"], p.get("next_week", False), final=now >= deadline(p["week"]))

if __name__ == "__main__":
    run_cli("01_topics", main)
