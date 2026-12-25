"""2.5 자동 검수 — 기획서 6-0. 규칙 검사 → 출처 검증 → 교차 모델 검수 → 등급.

    python -m pipeline.02b_auto_review                 # drafts/ 중 review.json 없는 초안 전부
    python -m pipeline.02b_auto_review <draft_id> ...  # 지정 초안
    python -m pipeline.02b_auto_review --auto-regenerate   # ⛔ 차단 건은 1회 자동 재생성 후 재검수

등급: pass(✅) / caution(⚠️) / pending(⏳) / block(⛔). 결과는 <draft>/review.json, 요약은 stdout.
config/models.yaml 에서 검수 단계가 provider: claude_code 면 ②의 본문 대조와 ③은 API 를 부르지 않고
⏳ 대기로 남긴다 (페이지 수집·규칙 검사는 여기서 끝냄). 이후 02c_external_review.py 로 내보내고 결과를 반영한다.
종료 코드는 검수 등급과 무관하게 실행 성공이면 0.
"""

from __future__ import annotations

import argparse
import importlib
import re
from urllib.parse import urlparse
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from pipeline import llm, sponsors, web
from pipeline.web import fetch_page, html_to_text  # noqa: F401 — 테스트·02c 가 이 모듈 이름으로 쓴다
from pipeline.common import (
    CONFIG_DIR,
    PRACTICE_KIND,
    blog_text,
    content_dir,
    draft_dirs,
    facts_text,
    find_draft,
    get_logger,
    load_draft,
    load_yaml,
    now_iso,
    prompt,
    read_prompt,
    render,
    run_cli,
    save_json,
    script_text,
    shortform_on,
)

log = get_logger("02b_auto_review")

GRADE_ICON = {"pass": "✅", "caution": "⚠️", "pending": "⏳", "block": "⛔"}
PAGE_CHARS = 60000  # 작성 모델이 본 만큼은 검수도 봐야 한다 (02_draft.SOURCE_CHARS 와 같게, 2026-12-10)
AI_DISCLOSURE = re.compile(r"AI[- ]generated", re.I)
BLOG_DISCLOSURE = re.compile(r"produced with AI assistance", re.I)
FACT_REF = re.compile(r"\[(F\d+)\]")


@dataclass
class Finding:
    check: str  # rules | sources | cross | style (문장으로 고칠 규칙 — 자동 수정 대상)
    severity: str  # block | caution | pending | info
    message: str
    quote: str = ""


# ---------------- ① 규칙 검사 (LLM 없음) ----------------

RULE_PATTERNS: list[tuple[str, str, re.Pattern]] = [
    ("clinic_name", "병원명으로 보이는 표현",
     re.compile(r"\b(?:[A-Z][\w&'.-]*\s+){1,4}(?:Clinic|Dermatology|Derma|Hospital|Medical Center|Skin Center|Aesthetic[s]?)\b")),
    ("clinic_name", "병원명으로 보이는 표현 (한글)", re.compile(r"[가-힣A-Za-z]{2,}(?:의원|피부과의원|클리닉|성형외과|병원)")),
    ("doctor_name", "의사명으로 보이는 표현", re.compile(r"\bDr\.?\s+[A-Z][a-z]+|[가-힣]{2,4}\s?원장")),
    ("phone", "전화번호", re.compile(r"\+82[\s-]?\d|\b0\d{1,2}-\d{3,4}-\d{4}\b|\(\d{3}\)\s?\d{3}-\d{4}")),
    ("booking", "예약·메신저 연락처",
     re.compile(r"(?:pf|open)\.kakao\.com|(?:wa|line)\.me/|kakao(?:talk)?\s*(?:id|channel)\b|whatsapp\s*[:+]\s*\d"
                r"|https?://\S*(?:/book|/reserv|booking)", re.I)),
    # 우리가 자격을 내세우는 표현만 (2026-11-05 운영자 결정) — "설문 대상 235명의 board-certified dermatologists",
    # "board-certified 의사에게 상담하라" 같은 제3자 설명·권고는 허용
    ("credential", "우리 자격·감수 표기 (허위 위험)",
     re.compile(r"medically[- ]reviewed"
                r"|\b(?:this|our)\s+(?:article|post|guide|page|content|information)\s+(?:was|is|has\s+been)\s+(?:\w+\s+)?"
                r"(?:reviewed|written|checked|verified|approved)\s+by\b"
                r"|\b(?:reviewed|written|checked|verified|approved)\s+by\s+(?:our\b|(?:a\s+)?board[- ]certified)"
                r"|\b(?:our|we(?:'re|\s+are))\s+(?:own\s+|in-house\s+)?(?:(?:board[- ]certified|licensed)\s+)?"
                r"(?:doctors?|dermatologists?|physicians?|surgeons?|nurses?|medical\s+(?:team|staff|experts?|advisors?|board))\b"
                r"|\bas\s+(?:an?\s+)?(?:(?:board[- ]certified|licensed)\s+)?(?:doctors?|dermatologists?|physicians?|nurses?"
                r"|medical\s+professionals?)\s*,\s*(?:we|I)\b"
                r"|(?:전문의|의사|의료진)\s?감수|감수\s?[:：]|(?:저희|우리)\s?(?:의사|전문의|의료진|원장)", re.I)),
    ("testimonial", "1인칭 체험담",
     re.compile(r"\bI\s+(?:got|tried|had|did|received|booked|went)\b|\bmy\s+(?:skin|treatment|experience|results?|face)\b"
                r"|\bwhen I\b|제가\s?받아", re.I)),
]

# 병원명 패턴에 걸려도 학회·기관·학술지 이름이면 제외 (예: American Academy of Dermatology)
# 제목식 대문자 표기의 일반 명사구 (예: "How To Choose A Clinic") 는 병원명이 아니다
GENERIC_WORDS = {
    "a", "an", "the", "your", "any", "each", "this", "that", "which", "what", "how", "to", "at", "in", "of", "for",
    "choose", "choosing", "find", "finding", "pick", "picking", "visit", "visiting", "before", "after", "and", "or",
    "korean", "korea", "seoul", "gangnam", "local", "licensed", "reputable", "right", "good", "skin", "dermatology",
    "derma", "aesthetic", "aesthetics", "medical", "cosmetic", "most", "many", "some", "every",
}
INSTITUTION = re.compile(r"\b(?:Academy|Association|Society|Journal|College|Institute|Ministry|Agency|Administration|Board"
                         # 출처로 이름을 밝히는 공공·학술 의료기관 (환자 안내문 출처, 2026-10-10) — 병원 홍보가 아니라 출처 표기
                         r"|Cleveland Clinic|Mayo Clinic|Memorial Sloan Kettering|Johns Hopkins|NHS|Teaching Hospitals)\b", re.I)

# 시술 × 여행 글의 날짜별 일정에는 시술 다음 날 관찰일이 있어야 한다 (_rules "observation day")
ITINERARY = re.compile(r"\bday\s*[1-9]\b", re.I)
OBSERVATION_DAY = re.compile(r"observation[\s-]day", re.I)
# "출처에 없다" 문장 — 섹션마다 되풀이돼 읽기 힘들었다 (2026-12-23 평가: 한 글에 최대 8번). 글당 한 번만, 넘치면 자동 수정으로 모은다
SOURCE_GAP = re.compile(r"[^.!?\n]*\b(?:none of (?:the|our) sources|no source we (?:found|used)|(?:the |our )?sources?"
                        r"(?: we (?:found|used|checked|reviewed|read))?(?: here| above| listed)?\s+"
                        r"(?:don['’]t|do not|didn['’]t|did not|doesn['’]t|does not))\b[^.!?\n]*[.!?]?", re.I)

# 화장품 글(content_type: skincare) 전용 — 의약품으로 오인될 표현 (화장품법 §13①1)
COSMETIC_PATTERNS = re.compile(
    r"\b(?:heal(?:s|ing)?|cures?|treats?|treating|repairs?\s+(?:wounds?|scars?|damaged\s+skin)|regenerat(?:es|ing)\s+(?:cells|skin)"
    r"|medical[- ]grade|prescription[- ]strength|clinically\s+proven|like\s+(?:botox|a\s+laser|an\s+injection|a\s+skin\s+booster))\b"
    r"|치료|재생시켜|의약품\s?수준", re.I)

NEGATION = re.compile(r"\b(?:not|never|no|none|nothing|neither|nor|without|can't|cannot|can not|don't|doesn't|isn't|aren't|"
                      r"won't)\b[^.]*$", re.I)
# 효과 보장 금지어 중 부정문이면 허용하는 것 (비교·최상급·전후 사진은 부정문이어도 차단)
NEGATABLE = re.compile(r"guarantee|risk[- ]?free|painless|permanent|cure|miracle|100%", re.I)

# 실제 금액만 (2026-12-25) — "price"·"cost" 낱말에 걸던 때 글 끝 확인 표("Whether the price includes VAT")로 거의 모든 글이 사람에게 갔다
_CUR = r"(?:USD|KRW|SGD|THB|CAD|EUR|GBP|JPY)"
PRICE = re.compile(rf"[$₩฿€£¥]\s?\d|\b{_CUR}\s?\d|\d\s?(?:만\s?)?(?:원|won\b(?!['’])|dollars?\b|{_CUR}\b)", re.I)


def _rank_targets() -> re.Pattern:
    """순위·최상급 표현이 금지되는 대상 = 시술·병원·의료인 (2026-11-05 운영자 결정).
    일반 명사 + procedures.yaml 시술 키워드 (화장품·여행 분류는 제외)."""
    words = ["clinics?", "hospitals?", "dermatologists?", "doctors?", "physicians?", "surgeons?", "practitioners?", "injectors?",
             "derms?", "medspas?", "med spas?", "treatments?", "procedures?", "lasers?", "injections?", "injectables?", "fillers?",
             "boosters?", "peels?", "facials?", "therap(?:y|ies)", "lifting", "lifts?"]
    for key, proc in (load_yaml("procedures.yaml").get("procedures") or {}).items():
        if key not in ("skincare", "travel"):
            words += [re.escape(k) for k in proc.get("keywords") or []]
    return re.compile(r"\b(?:" + "|".join(words) + r")\b|병원|의원|피부과|클리닉|시술|레이저|주사|필러|보톡스|의사|원장|의료진", re.I)


class RankPattern:
    """순위·최상급 표현: 같은 문장 안 가까이(앞뒤 RANK_WINDOW 자)에 시술·병원이 있을 때만 걸린다.
    "best korean sunscreen", "the best time to visit" 는 허용, "the best clinic", "Seoul's #1 Rejuran" 은 차단.
    search/finditer 만 쓰므로 02b·social·reddit·sponsors 가 그대로 쓴다."""
    WINDOW = 60

    def __init__(self, pattern: re.Pattern, targets: re.Pattern):
        self.pattern, self.targets = pattern, targets

    def _near(self, text: str, m: re.Match) -> bool:
        before = re.split(r"[.!?\n]", text[max(0, m.start() - self.WINDOW):m.start()])[-1]
        after = re.split(r"[.!?\n]", text[m.end():m.end() + self.WINDOW])[0]
        return bool(self.targets.search(before) or self.targets.search(after))

    def finditer(self, text: str):
        return (m for m in self.pattern.finditer(text) if self._near(text, m))

    def search(self, text: str):
        return next(self.finditer(text), None)


def load_banned(path: Path | None = None) -> list[tuple[str, re.Pattern | RankPattern]]:
    """"rank:" 로 시작하는 항목은 시술·병원 순위일 때만 금지 (RankPattern). 그 뒤는 일반 항목처럼 "re:" 또는 문구."""
    out = []
    targets = None
    for raw in (path or CONFIG_DIR / "banned_terms.txt").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        rank = line.startswith("rank:")
        line = line.removeprefix("rank:")
        if line.startswith("re:"):
            term, pat = line[3:], re.compile(line[3:], re.I)
        else:
            esc = re.escape(line)
            # 단어 문자로 시작/끝나는 항목만 경계 적용 (한글·기호 포함 항목은 부분 일치)
            left = r"\b" if re.match(r"[A-Za-z0-9]", line) else ""
            right = r"\b" if re.search(r"[A-Za-z0-9]$", line) and not line.endswith("%") else ""
            term, pat = line, re.compile(left + esc + right, re.I)
        if rank:
            targets = targets or _rank_targets()
            pat = RankPattern(pat, targets)
        out.append((term, pat))
    return out


def content_texts(draft: dict) -> dict[str, str]:
    """검사 대상 본문 (출처 목록은 제외 — 출처 URL·제목에 병원명이 있어도 본문 노출이 아님)."""
    sf = draft.get("shortform") or {}
    blog = draft.get("blog") or {}
    script = "\n".join(
        [sf.get("title", ""), sf.get("hook", "")]
        + [f"{ln.get('voice', '')}\n{ln.get('caption', '')}\n{ln.get('visual', '')}" for ln in sf.get("lines", [])]
        + sf.get("hashtags", [])
    )
    return {
        "script": script,
        "blog": "\n".join([blog.get("title", ""), blog.get("meta_description", ""), blog.get("markdown", "")]),
    }


def _generic(phrase: str) -> bool:
    *words, _suffix = phrase.split()
    return all(w.lower().strip("'.-") in GENERIC_WORDS for w in words)


def _in_question(text: str, m: re.Match) -> bool:
    """일치 부분이 들어 있는 문장이 물음표로 끝나는지."""
    end = re.search(r"[.!?\n]", text[m.end():])
    return bool(end) and end.group(0) == "?"


# 화장품 효능 주장이 아닌 쓰임 (2026-10-15 W43-01 오탐): "treat X as", 시술하는 병원·의사, 시술 뒤 피부가 낫는 중, 따옴표로 인용한 금지 주장
COSMETIC_OK_AFTER = re.compile(r"\s*(?:\S+\s+){0,5}?as\b|\s+(?:clinic|clinics|doctor|doctors|dermatologist|physician|provider|team)\b", re.I)
COSMETIC_OK_HEALING = re.compile(r"(?:skin|it|it's|is|still|while|after)\s+(?:is\s+|still\s+)?healing|healing\s+(?:skin|period|window|process|phase|time)", re.I)


def _cosmetic_context_ok(text: str, m: re.Match) -> bool:
    word = m.group(0).lower()
    before, after = text[max(0, m.start() - 25):m.start()], text[m.end():m.end() + 40]
    if before.rstrip().endswith(("\"", "'", "“", "‘")):
        return True  # 'it will "treat" a skin condition' — 금지 주장을 설명하는 인용
    if word.startswith("treat") and COSMETIC_OK_AFTER.match(after):
        return True
    if word.startswith("heal") and COSMETIC_OK_HEALING.search(text[max(0, m.start() - 20):m.end() + 15]):
        return True
    return False


def _snippet(text: str, m: re.Match, pad: int = 30) -> str:
    return text[max(0, m.start() - pad) : m.end() + pad].replace("\n", " ").strip()


# 규칙(_rules.md)이 직접 안내하라고 한 공식 명단 — 사실 목록에 없어도 본문 링크 허용 (2026-11-14: 이 링크로 ⛔ 가 났다)
OFFICIAL_LINKS = {"https://www.medicalkorea.or.kr/en/registeredhospitals"}
PRODUCT_TITLE_END = re.compile(r"\s*[|-]\s*OLIVE YOUNG Global\s*$", re.I)


def product_names(draft: dict) -> list[str]:
    """출처로 인용한 올리브영 글로벌 제품 페이지의 제품명."""
    from pipeline import affiliates
    return [PRODUCT_TITLE_END.sub("", f.get("source_title", "")) for f in draft.get("facts", [])
            if affiliates.is_product_url(f.get("url", "")) and f.get("source_title")]


def check_rules(draft: dict, banned: list[tuple[str, re.Pattern]] | None = None) -> tuple[list[Finding], set[str]]:
    """반환: (발견 목록, 항상 사람 검수 사유)"""
    banned = banned if banned is not None else load_banned()
    findings: list[Finding] = []
    human: set[str] = set()
    texts = content_texts(draft)
    fact_urls = {f.get("url", "") for f in draft.get("facts", [])}
    sponsor = draft.get("sponsor")
    sponsor_names = [sponsor["name_en"], sponsor["name_ko"]] if sponsor else []
    products = product_names(draft)

    for where, text in texts.items():
        for term, pat in banned:
            for m in pat.finditer(text):
                if NEGATABLE.search(term) and NEGATION.search(text[max(0, m.start() - 30):m.start()]):
                    continue  # "can't be guaranteed", "aren't risk-free" 는 오히려 바람직한 단서 표현
                # 정규식 대신 실제로 걸린 문구를 보여준다 (텔레그램에서 읽기 쉽게)
                findings.append(Finding("rules", "block", f"[{where}] 금지 표현: {m.group(0)}", _snippet(text, m)))
        for kind, label, pat in RULE_PATTERNS:
            for m in pat.finditer(text):
                if kind == "clinic_name" and (INSTITUTION.search(_snippet(text, m)) or _generic(m.group(0))):
                    continue
                if kind == "clinic_name" and any(n in _snippet(text, m, 60) for n in sponsor_names):
                    continue  # 스폰서 글의 광고주 병원명은 허용
                if kind == "clinic_name" and any(" ".join(m.group(0).split()[-2:]) in n for n in products):
                    continue  # 출처로 인용한 올리브영 제품명 ("Bepanthol Derma …") 은 병원명이 아니다 (2026-11-14).
                    # 걸린 말의 끝 두 단어로 본다 — 앞에 "The" 같은 말이 같이 잡힌다 ("The Bepanthol Derma", 2026-11-15)
                if kind == "testimonial" and _in_question(text, m):
                    continue  # FAQ 의 독자 질문 ("How should I protect my skin?") 은 체험담이 아니다
                findings.append(Finding("rules", "block", f"[{where}] {label}", _snippet(text, m)))
                if kind in ("clinic_name", "doctor_name"):
                    human.add("병원·의사 언급")
        for m in re.finditer(r"https?://[^\s)\]>\"']+", text):
            url = m.group(0).rstrip(".,")
            if sponsor and urlparse(url).netloc.lower().removeprefix("www.") == sponsors.official_host(sponsor):
                continue  # 광고주 공식 사이트 링크만 허용
            if url not in fact_urls and url not in OFFICIAL_LINKS:
                findings.append(Finding("rules", "block", f"[{where}] 출처 목록에 없는 URL", m.group(0)))
        if PRICE.search(text):
            human.add("가격 포함")

    sf = draft.get("shortform") or {}
    if not AI_DISCLOSURE.search(sf.get("on_screen_disclosure", "")):
        findings.append(Finding("rules", "block", "[script] 영상 내 'AI-generated' 표기 없음 (AI 기본법 §31)"))
    if not BLOG_DISCLOSURE.search(texts["blog"]):
        findings.append(Finding("rules", "block", "[blog] AI 활용·출처 기반 고지 문장 없음"))

    # 구매 링크 목록은 코드가 출처 제품명으로 만든다 — 본문에 이름이 없어도 그 제품명을 같이 본다
    findings += check_sponsor(draft, texts, human) if sponsor else check_no_sponsor_names({**texts, "products": "\n".join(products)})
    if draft.get("content_type") == "skincare":
        for where, text in texts.items():
            for m in COSMETIC_PATTERNS.finditer(text):
                if NEGATION.search(text[max(0, m.start() - 30):m.start()]) or _cosmetic_context_ok(text, m):
                    continue  # "cosmetics can't claim to treat..." 같은 설명은 허용
                findings.append(Finding("rules", "block", f"[{where}] 화장품을 의약품처럼 표현 (화장품법 §13): '{m.group(0)}'",
                                        _snippet(text, m)))
        findings += check_affiliate_products(draft)

    gaps = [m.group(0).strip() for m in SOURCE_GAP.finditer(texts["blog"])]
    if len(gaps) > 1:
        findings.append(Finding("style", "caution", f"[blog] '출처에 없다' 문장 {len(gaps)}번 — Say what the sources don't cover "
                                "only once: merge these into one sentence where a reader would expect it and delete the others",
                                " / ".join(gaps)))

    if draft.get("content_type") == "procedure_travel" and ITINERARY.search(texts["blog"]) \
            and not OBSERVATION_DAY.search(texts["blog"]):
        findings.append(Finding("rules", "block", "[blog] 시술 여행 일정에 시술 다음 날 관찰일(observation day) 없음"))

    # 출처 연결: 모든 사실 참조가 실제 사실 목록에 있어야 한다
    known = {f["id"] for f in draft.get("facts", [])}
    refs = set(FACT_REF.findall(texts["blog"]))
    for ln in sf.get("lines", []):
        refs |= set(ln.get("fact_ids", []))
    for fid in sorted(refs - known):
        findings.append(Finding("rules", "block", f"존재하지 않는 사실 참조 {fid} (출처 없는 주장)"))
    findings += check_clinic_sources(draft, refs)
    if any(f.get("kind") == PRACTICE_KIND and f["id"] in refs for f in draft.get("facts", [])):
        human.add("병원 사이트 공통 정보 포함")
    if not FACT_REF.search(texts["blog"]):
        findings.append(Finding("rules", "block", "[blog] 사실 참조 [F#] 가 하나도 없음"))
    for i, ln in enumerate(sf.get("lines", []), 1):
        if re.search(r"\d", ln.get("voice", "")) and not ln.get("fact_ids"):
            findings.append(Finding("rules", "block", f"[script] {i}번 줄 수치에 출처 없음", ln.get("voice", "")))
    return findings, human


def check_clinic_sources(draft: dict, used: set[str]) -> list[Finding]:
    """사용된 사실의 출처가 병원 사이트로 보이면 주의 (사이트별 1건). 스폰서 글의 광고주 공식 사이트는 제외."""
    sponsor_host = sponsors.official_host(draft["sponsor"]) if draft.get("sponsor") else None
    by_host: dict[str, list[str]] = defaultdict(list)
    for f in draft.get("facts", []):
        host = web.host(f.get("url", ""))
        if f.get("kind") == PRACTICE_KIND:
            continue  # 여러 병원 공통 실무 정보 — 작성 단계에서 3곳 이상 확인, 링크 없이 게시 (사람 확인 항목으로 따로)
        if f["id"] in used and host != sponsor_host and web.is_clinic_host(host):
            by_host[host].append(f["id"])
    return [Finding("rules", "caution", f"병원 사이트로 보이는 출처 [{','.join(ids)}] — 논문·정부·학회 출처로 교체 권장", host)
            for host, ids in by_host.items()]


def check_sponsor(draft: dict, texts: dict[str, str], human: set[str]) -> list[Finding]:
    """스폰서 글: 광고 표시·계약·심의번호 (기획서 12-1-1). 병원 확인은 03_review 에서 강제."""
    sponsor = draft["sponsor"]
    findings = [Finding("rules", "block", f"[sponsor] {p}") for p in sponsors.problems(sponsor)]
    disclosure = (draft.get("shortform") or {}).get("on_screen_disclosure", "")
    if sponsors.short_disclosure(sponsor).split(" · ")[0] not in disclosure or "Advertisement" not in disclosure:
        findings.append(Finding("rules", "block", "[script] 영상 내 스폰서 광고 표시 없음", disclosure))
    if not re.search(rf"{sponsors.label(sponsor)} content.*advertisement by {re.escape(sponsor['name_en'])}", texts["blog"], re.I):
        findings.append(Finding("rules", "block", "[blog] 스폰서 광고 표시 없음 (표시광고법 — 대가 관계 명시)"))
    human.add(f"스폰서 광고({sponsor['name_ko']}) — 병원 확인 필요")
    return findings


def check_affiliate_products(draft: dict) -> list[Finding]:
    """제휴 화장품 글이 인용한 올리브영 글로벌 제품이 지금 팔리는지 (2026-11-11 — 출처 페이지가 사라진 제품인 경우가 있었다).
    사라진 제품은 구매 링크에서 빠지므로 본문에서도 빼거나 다른 제품으로 — 품절은 참고만."""
    from pipeline import affiliates
    if not affiliates.applies(draft):
        return []
    out = []
    for item in affiliates.products(draft):
        state = affiliates.product_status(item["id"])
        if state["status"] == "gone":
            out.append(Finding("rules", "caution", f"[blog] 올리브영 글로벌에서 사라진 제품 ({item['fact_id']}) — 구매 링크 없이 나갑니다. "
                                                     "본문에서 빼거나 다른 제품으로", item["name"]))
        elif state.get("name") and not affiliates.same_product(item["name"], state["name"]):
            out.append(Finding("rules", "caution", f"[blog] 출처 제목과 실제 올리브영 제품이 다릅니다 ({item['fact_id']}) — 실제: {state['name']}. "
                                                     "구매 링크는 실제 제품명으로 나갑니다. 본문이 말하는 제품이 맞는지 확인", item["name"]))
        elif state["status"] == "soldout":
            out.append(Finding("rules", "info", f"[blog] 올리브영 글로벌 품절 제품 ({item['fact_id']}) — 링크는 나갑니다", item["name"]))
    return out


def check_no_sponsor_names(texts: dict[str, str]) -> list[Finding]:
    """중립 정보 글에는 스폰서 병원이 등장하면 안 된다 (트랙 분리 — 대가 받은 병원의 숨은 노출 방지).
    운영 주체와 이해관계가 있는 병원·브랜드(sponsors.yaml related)도 같다 — 광고면 광고 표시 (2026-12-23 운영자 결정)."""
    try:
        registered = sponsors.load().values()
        linked = sponsors.related()
    except sponsors.SponsorError as e:
        return [Finding("rules", "block", f"스폰서 목록 오류로 확인 불가: {e}")]
    findings = []
    for s in registered:
        for name in (s["name_en"], s["name_ko"], sponsors.official_host(s)):
            for where, text in texts.items():
                if name and name.lower() in text.lower():
                    findings.append(Finding("rules", "block", f"[{where}] 중립 글에 스폰서 병원 노출: {s['id']}", name))
    for r in linked:
        for name in (r.get("name_en"), r.get("name_ko"), sponsors.official_host(r) if r.get("official_url") else ""):
            # 낱말 단위로 본다 — 짧은 브랜드명이 다른 낱말 속에서 걸리지 않게 (Form → information)
            pat = name and re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.I)
            for where, text in texts.items():
                if pat and pat.search(text):
                    findings.append(Finding("rules", "block", f"[{where}] 중립 글에 관련 업체 노출 — 광고(스폰서 글)로만", name))
    return findings


# ---------------- ② 출처 검증 ----------------

def check_sources(draft: dict, fetch=fetch_page) -> tuple[list[Finding], list[dict]]:
    """사용된 사실만 검증. 404·연결 실패·본문 불일치는 차단, 봇 차단(401/403/429)·PDF 는 주의."""
    texts = content_texts(draft)
    used = set(FACT_REF.findall(texts["blog"]))
    for ln in (draft.get("shortform") or {}).get("lines", []):
        used |= set(ln.get("fact_ids", []))
    by_url: dict[str, list[dict]] = defaultdict(list)
    for f in draft.get("facts", []):
        if f["id"] in used:
            by_url[f["url"]].append(f)

    findings: list[Finding] = []
    details: list[dict] = []
    external = llm.is_external("source_check")
    for url, facts in by_url.items():
        ids = ",".join(f["id"] for f in facts)
        status, page = fetch(url)
        entry = {"url": url, "status": status, "fact_ids": [f["id"] for f in facts], "facts": {}}
        details.append(entry)
        if status in (401, 403, 429):
            findings.append(Finding("sources", "caution", f"출처 접속 차단({status}) — 사람이 확인 [{ids}]", url))
            continue
        if status != 200:
            findings.append(Finding("sources", "block", f"출처 접속 실패({status or '연결 오류'}) [{ids}]", url))
            continue
        if len(page) < 200:
            findings.append(Finding("sources", "caution", f"출처 본문 추출 불가(스캔 PDF·스크립트 렌더링 등) — 사람이 확인 [{ids}]", url))
            continue
        if external:  # 본문 대조는 Claude Code 가 한다 — 수집한 본문을 넘긴다
            entry["page_excerpt"] = web.excerpt(page, PAGE_CHARS)
            findings.append(Finding("sources", "pending", f"출처 본문 대조 대기 [{ids}]", url))
            continue
        text = render(read_prompt("source_check"), url=url, page=web.excerpt(page, PAGE_CHARS),
                      claims="\n".join(f"[{f['id']}] {f['text']}" for f in facts))
        data, _ = llm.generate_json("source_check", text)
        verdicts = {r.get("id"): r for r in data.get("results", [])}
        for f in facts:
            r = verdicts.get(f["id"], {"verdict": "unsupported", "evidence": "(판정 누락)"})
            entry["facts"][f["id"]] = r
            if r.get("verdict") == "unsupported":
                findings.append(Finding("sources", "block", f"출처에 없는 주장 [{f['id']}]", f["text"]))
            elif r.get("verdict") == "weak":
                findings.append(Finding("sources", "caution", f"출처 근거 약함 [{f['id']}]", f["text"]))
    return findings, details


# ---------------- ③ 교차 모델 검수 ----------------

def check_cross(draft: dict) -> tuple[list[Finding], dict]:
    if llm.is_external("cross_review"):
        return [Finding("cross", "pending", "Claude Code 교차 검수 대기")], {"pending": True}
    text = prompt("cross_review", today=date.today().isoformat(), facts=facts_text(draft.get("facts", []), quotes=True),
                  script=script_text(draft) if shortform_on() else "(no short-form video is produced — review the blog only)",
                  blog=blog_text(draft))
    data, result = llm.generate_json("cross_review", text)
    findings = [
        Finding("cross", "caution", f"[{f.get('where', '?')}/{f.get('severity', 'minor')}] {f.get('issue', '')}"
                f" → {f.get('suggestion', '')}", f.get("quote", ""))
        for f in data.get("findings", [])
    ]
    return findings, {"model": result.model, "overall": data.get("overall", ""), "raw": data.get("findings", [])}


# ---------------- 등급 ----------------

def grade(findings: list[Finding]) -> str:
    """① 금지 항목 또는 ② 출처 실패 → 차단. 외부 검수 미완료 → 대기. ③ 지적 또는 ② 약한 출처 → 주의."""
    severities = {f.severity for f in findings}
    if "block" in severities:
        return "block"
    if "pending" in severities:
        return "pending"
    if "caution" in severities:
        return "caution"
    return "pass"


def is_first_of_type(draft: dict) -> bool:
    """새 콘텐츠 유형의 첫 게시물 여부 — 승인 이후 단계에 같은 유형이 없으면 첫 게시물."""
    for state in ("approved", "rendered", "ready_to_publish", "published"):
        for d in draft_dirs(state):
            if load_draft(d).get("content_type") == draft.get("content_type"):
                return False
    return True


def review(path: Path, fetch=fetch_page) -> dict:
    draft = load_draft(path)
    rule_findings, human = check_rules(draft)
    findings = list(rule_findings)
    source_findings, source_details = check_sources(draft, fetch)
    findings += source_findings
    cross_findings, cross = check_cross(draft)
    findings += cross_findings
    if not shortform_on():  # 숏폼 중단: 대본은 게시되지 않으므로 대본 지적은 뺀다
        findings = [f for f in findings if not f.message.startswith("[script")]
    for issue in (draft.get("precheck") or {}).get("issues", []):  # 생성 모델 자체 점검은 참고용
        findings.append(Finding("precheck", "info", f"[1차 점검/{issue.get('severity')}] {issue.get('fix', '')}",
                                issue.get("quote", "")))
    if is_first_of_type(draft):
        human.add(f"새 유형 첫 게시물({draft.get('content_type')})")
    g = grade(findings)
    result = {
        "draft_id": draft["id"],
        "grade": g,
        "reviewed_at": now_iso(),
        "always_human": sorted(human),
        "findings": [asdict(f) for f in findings],
        "sources": source_details,
        "cross_review": cross,
        "regenerated": draft.get("regenerated", 0),
    }
    save_json(path / "review.json", result)
    return result


def summary_line(result: dict, title: str = "") -> str:
    g = result["grade"]
    top = next((f for f in result["findings"] if f["severity"] == g), None)
    if top is None:
        reason = " 자동점검 통과"
    else:
        reason = f" {top['message']}" + (f" “{top['quote'][:60]}”" if top["quote"] else "")
        extra = sum(1 for f in result["findings"] if f["severity"] in ("block", "caution", "pending")) - 1
        reason += f" 외 {extra}건" if extra > 0 else ""
    human = f" 👤{', '.join(result['always_human'])}" if result["always_human"] else ""
    return f"{GRADE_ICON[g]} {title or result['draft_id']}:{reason}{human}"


def regeneration_note(result: dict) -> str:
    items = [f"- {f['message']}: {f['quote'][:120]}" for f in result["findings"] if f["severity"] == "block"]
    return "Automatic review blocked this draft. Fix every item below, keep everything else:\n" + "\n".join(items[:20])


def fixable(result: dict) -> list[dict]:
    """문장을 고쳐 해결할 수 있는 ⚠️ 지적: 교차 검수 지적, 출처 근거 약함·출처에 없는 주장.
    (PDF·접속 차단·병원 사이트 출처처럼 문장으로 못 고치는 것은 사람에게)"""
    return [f for f in result["findings"] if f["severity"] in ("caution", "block")
            and (f["check"] in ("cross", "style")
                 or (f["check"] == "sources" and ("근거 약함" in f["message"] or "출처에 없는" in f["message"])))]


def review_with_regeneration(path: Path, fetch=fetch_page) -> dict:
    """검수 후 ⛔ 이면 자동 재생성 1회 → 재검수 (기획서 6-0).
    ⚠️ 이고 문장으로 고칠 지적이 있으면 사람에게 보내기 전에 지적된 문장만 자동 수정 1회 → 재검수."""
    draft_mod = importlib.import_module("pipeline.02_draft")
    result = review(path, fetch)
    try:
        if result["grade"] == "block" and result["regenerated"] == 0:
            log.info("차단 → 자동 재생성 1회: %s", path.name)
            draft_mod.revise(path.name, regeneration_note(result), auto=True)
            result = review(path, fetch)
        items = fixable(result)
        if result["grade"] == "caution" and items and not load_draft(path).get("autofixed"):
            log.info("⚠️ 지적 %d건 → 사람 검수 전 자동 수정 1회: %s", len(items), path.name)
            draft_mod.fix(path.name, items)
            result = review(path, fetch)
    except llm.RateLimited:
        (path / "review.json").unlink(missing_ok=True)  # 검수 전 상태로 되돌려 다음 실행 때 다시 검수·재생성
        raise
    return result


def unreviewed_drafts() -> list[Path]:
    return [p for p in draft_dirs("drafts") if not (p / "review.json").exists()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="초안 자동 검수")
    parser.add_argument("draft_ids", nargs="*")
    parser.add_argument("--all", action="store_true", help="이미 검수된 초안도 다시 검수")
    parser.add_argument("--auto-regenerate", action="store_true", help="차단 건 1회 자동 재생성 후 재검수")
    args = parser.parse_args(argv)

    if args.draft_ids:
        paths = []
        for draft_id in args.draft_ids:
            state, path = find_draft(draft_id)
            if state != "drafts":
                raise ValueError(f"{draft_id} 는 {state}/ 에 있습니다 (drafts/ 만 검수)")
            paths.append(path)
    else:
        paths = draft_dirs("drafts") if args.all else unreviewed_drafts()
    if not paths:
        log.info("검수할 초안 없음")
        return 0

    failed = 0
    for path in paths:  # 한 건이 실패해도 나머지는 검수한다
        try:
            result = review_with_regeneration(path) if args.auto_regenerate else review(path)
        except Exception as e:  # noqa: BLE001 — 재생성 중 LLM 오류 등
            log.exception("검수 실패: %s", path.name)
            print(f"❗ {path.name}: 검수 실패 — {e}")
            failed += 1
            continue
        print(summary_line(result, load_draft(path)["shortform"].get("title", "")))
    return 1 if failed else 0


if __name__ == "__main__":
    run_cli("02b_auto_review", main)
