"""등록 외국인환자 유치 의료기관의 예약·상담 채널 (2026-11-30, docs/clinic-contact-links-plan.md).

대상 = 메디컬코리아 등록 병원 목록(진흥원이 운영하는 공식 영문 목록) 중
  ① 심평원 진료과목에 피부과(14)·성형외과(08)가 있는 곳 — 등록 목록(영문) ↔ 심평원(한글)을 서로 다른 근거 2개 이상
     (홈페이지 도메인·전화·도로명 주소)으로 맞춘 곳만. 후보가 여럿이거나 근거가 하나뿐이면 공공데이터포털 한글 등록 명단
     (3050000, 상호명·시도)에 있는 후보가 딱 한 곳일 때 그곳으로 정하고(ko_registry), 따로 검증하는 층(match_ko)에 넣는다
  ② 다른 과로 등록됐지만 자기 공식 사이트 글에 서로 다른 미용 시술(procedures.yaml site_terms)이 2개 이상 나오는 곳
채널 = 그 병원 공식 사이트(또는 등록 목록)에 걸린 예약 → 상담 링크(앱 대화·예약 페이지·상담 폼), 없으면 인스타그램·위챗,
그것도 없으면 등록 목록의 국제진료센터 전화·이메일(없으면 심평원 대표 전화). 중개·후기 플랫폼은 찾지 않고, 등록 유치업자
(대행업체) 번호·이메일과 체인이 아닌데 여러 병원이 같이 쓰는 채널은 내지 않는다.
우리는 고르지 않고(순서 고정), 예약·상담을 받거나 전달하지 않으며, 결과를 기록하지 않는다 (기획서 12-3).
표시: site.yaml clinic_contacts 를 켜고, 층화 무작위 검증(sample → verify)을 통과한 층만. 한국 방문자에게는 채널 줄을 숨긴다.

    python -m pipeline.clinic_contacts refresh               # 등록 병원·유치업자 목록 + 심평원 전국 피부과·성형외과 (월 1회)
    python -m pipeline.clinic_contacts collect [--limit N]   # 공식 사이트에서 채널 모으기 (30일 지난 곳만 — 끊겨도 이어서)
    python -m pipeline.clinic_contacts ko-registry           # 한글 등록 명단(공공데이터포털 3050000)만 받아 매칭 다시 (refresh 도 받는다)
    python -m pipeline.clinic_contacts status                # 매칭·수집·검증 요약
    python -m pipeline.clinic_contacts sample [--seed N] [--stratum 층 ...]  # 층화 표본 → content/clinics/verify/<날짜>.json
    python -m pipeline.clinic_contacts verify [list | mark <번호> ok|bad [메모]]
    python -m pipeline.clinic_contacts scheduled             # 크론(매일 03:00): 둘째 월요일 월간 갱신·실패 재시도·2주 변동 점검
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import http.client
import json
import math
import os
import random
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

from pipeline import clinics
from pipeline.common import content_dir, get_logger, load_env_file, load_json, load_yaml, now_iso, run_cli, save_json

log = get_logger("clinic_contacts")

REGISTRY = "https://www.medicalkorea.or.kr/en/registeredhospitals"
FACILITATORS = "https://www.medicalkorea.or.kr/en/registeredfacilitators"
USER_AGENT = "Mozilla/5.0 (compatible; clinic-contact-check/1.0)"
DELAY = 1.0               # 같은 호스트에 1초에 1요청
MAX_BYTES = 1_500_000
RECHECK_DAYS = 30
DROP_GUARD = 0.8          # 읽은 행 수가 지난번의 80% 아래면 갱신하지 않는다 (페이지 구조 변경 의심 — 데이터는 지우지 않음)
MAX_PAGES = 3             # 첫 화면 외에 더 읽는 같은 사이트 페이지 (예약·상담·영문)
WORKERS = 4               # 동시에 읽는 병원 수 (병원마다 사이트가 달라 사이트당 1초 1요청은 그대로)
NET_DOWN = 15             # 연결 실패가 연달아 이만큼이면 우리 회선 문제로 보고 멈춘다 (병원을 "닫힘"으로 잘못 적지 않게)
SUBJECTS = {"14": "dermatology", "08": "plastic_surgery"}
SKIP_TYPES = re.compile(r"dent|korean medicine", re.I)   # 치과·한방은 대상 아님
SAMPLE_PER, CENSUS_MAX, MAX_ERROR = 30, 20, 0.05          # 층마다 30개, 20개 이하면 전수, Wilson 95% 상한 5%
# 정기 실행 (2026-12-07 운영자 결정): 매월 둘째 월요일 갱신 — 실패하면 다음 날부터 매일 다시, 3일째도 실패하면 바로 알림.
# 등록 목록은 월 단위로 바뀌는 것으로 보여(목록 기준 "10. 2026") 2주마다 목록 기준만 확인해 6개월 기록 → 월 단위가 확실하면 점검을 뺀다
RETRY_DAYS = 3
CHECK_EVERY_DAYS = 14
CHECK_UNTIL = date(2027, 6, 7)

TYPE_ORDER = ["naver_booking", "site_booking", "kakao", "whatsapp", "line", "site_form", "instagram", "wechat", "tel", "email"]
ROLE_ORDER = {"booking": 0, "consult": 1, "sns": 2, "phone": 3}
MESSENGERS = {"kakao", "whatsapp", "line"}
OWNER_LISTED = {"registry", "naver"}   # 병원이 등록 목록·네이버 업체 정보에 직접 올린 링크

# 계정 단위 주소인 플랫폼 — 도메인이 아니라 계정(첫 경로)으로 구별한다. 홈페이지가 이것뿐이면 blog_only
ACCOUNT_HOSTS = {"blog.naver.com", "instagram.com", "facebook.com", "youtube.com", "linktr.ee", "x.com", "twitter.com", "litt.ly"}
IG_RESERVED = {"p", "reel", "reels", "explore", "accounts", "stories", "tv", "direct", "about", "developer", "legal", "share"}
BOOK_WORDS = re.compile(r"예약|reserv|booking|\bbook\b|appointment|预约|預約|予約", re.I)
FRAME_SRC = re.compile(r"""<frame\s[^>]*?src=["']([^"']+)""", re.I)
REDIRECT = re.compile(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]*?content=["']?\s*\d+\s*;\s*url=([^"'>\s]+)|"""
                      r"""(?:document|window|top|self)\.location(?:\.href)?\s*=\s*["']([^"']+)["']""", re.I)  # 스크립트·meta 로 넘기는 첫 화면
KAKAO_SDK_ID = re.compile(r"""(?:plusFriendId|channelPublicId)["']?\s*[:=]\s*["'](_[A-Za-z0-9]+)["']""", re.I)  # 카카오 SDK 버튼 — 주소 없이 채널 id 만
KAKAO_PAGE = re.compile(r"kakao|카카오|카톡", re.I)   # 카카오 채널로 넘겨 주는 자기 사이트 페이지 (kakao.html 등)
KAKAO_PAGE_IN_SCRIPT = re.compile(r"""["']((?:https?://[^"'\s]+)?/[^"'\s]*kakao[^"'\s]*\.(?:php|html?|asp|jsp)[^"'\s]*)["']""", re.I)
NAVER_ONLY = re.compile(r"네이버|naver", re.I)
MESSENGER_WORDS = re.compile(r"카카오|카톡|kakao|talk|whats\s*app|왓츠앱|line|라인", re.I)
CONSULT_WORDS = re.compile(r"상담|문의|consult|inquir|enquir|contact|counsel|咨询|諮詢|相談|問い合わせ", re.I)
FOREIGN_WORDS = re.compile(r"english|global|international|foreign|외국인|국제", re.I)
LANG_PATH = re.compile(r"/(en|eng|english|cn|zh|chn|chinese|jp|ja|jpn|japanese|ru|rus|th|vn|vi|global|intl)(?:/|$|[._?#])", re.I)
NOT_CONTACT = re.compile(r"가맹|개원|창업|franchise|affiliat|brand|입점|제휴|모델|model|이벤트|event|오시는|location|의료진|원장|doctor|비급여|"
                         r"의료비|price|비용|news|소식|공지|채용|recruit|career|후기|review|english|global|column|칼럼|blog|블로그|magazine|매거진", re.I)  # 예약·상담이 아닌 문의·안내 페이지
ERROR_TITLE = re.compile(r"오류|에러|error|not found|404|페이지를 찾을 수", re.I)
URL_IN_TEXT = re.compile(r"https?://[^\s'\"<>()\\]+")

CHANNEL_URLS = [  # (종류, 패턴, 정규화) — 병원 사이트·등록 목록에 걸린 주소만 쓴다
    ("naver_booking", re.compile(r"https?://(?:m\.)?booking\.naver\.com/booking/(\d+)/bizes/(\d+)", re.I),
     lambda m: f"https://booking.naver.com/booking/{m[1]}/bizes/{m[2]}"),
    ("kakao", re.compile(r"https?://pf\.kakao\.com/(_[A-Za-z0-9]+)", re.I), lambda m: f"https://pf.kakao.com/{m[1]}"),
    ("kakao", re.compile(r"https?://plus\.kakao\.com/home/(@?[^\s\"'<>/?#]+)", re.I),
     lambda m: f"https://plus.kakao.com/home/{urllib.parse.quote(urllib.parse.unquote(m[1]), safe='@')}"),
    ("kakao", re.compile(r"https?://open\.kakao\.com/o/([A-Za-z0-9]+)", re.I), lambda m: f"https://open.kakao.com/o/{m[1]}"),
    ("whatsapp", re.compile(r"https?://(?:wa\.me/|(?:api|web)\.whatsapp\.com/send/?\?(?:[^\"'\s<>]*?&(?:amp;)?)?phone=)\+?(\d{8,15})", re.I),
     lambda m: f"https://wa.me/{re.sub(r'^820', '82', m[1])}"),  # +82 뒤 국내 0 이 남은 번호는 열리지 않는다
    ("line", re.compile(r"https?://(lin\.ee/[A-Za-z0-9]+|line\.me/R/ti/p/[%@~\w.-]+|line\.me/ti/p/[%@~\w.-]+|page\.line\.me/[@%\w.-]+)", re.I),
     lambda m: "https://" + m[1]),
    ("instagram", re.compile(r"https?://(?:www\.)?instagram\.com/([A-Za-z0-9_.]{2,30})(?![A-Za-z0-9_.])", re.I),
     lambda m: None if m[1].lower().strip(".") in IG_RESERVED else f"https://www.instagram.com/{m[1]}/"),
    ("wechat", re.compile(r"https?://(u\.wechat\.com/[\w-]+|weixin\.qq\.com/r/[\w-]+)", re.I), lambda m: "https://" + m[1]),
]


class ContactError(RuntimeError):
    pass


# ---------------- 파일 ----------------

def data_dir() -> Path:
    return content_dir() / "clinics"


def registry_file() -> Path:
    return data_dir() / "registry.json"


def hira_file() -> Path:
    return data_dir() / "hira_all.json"


def contacts_file() -> Path:
    return data_dir() / "contacts.json"


def verify_dir() -> Path:
    return data_dir() / "verify"


# ---------------- 받기 ----------------

def _decode(raw: bytes, charset: str | None) -> str:
    if not charset:  # 국내 병원 사이트는 EUC-KR 이 아직 많다 — 헤더에 없으면 문서 안 meta 로
        m = re.search(rb'charset\s*=\s*["\']?([A-Za-z0-9_-]+)', raw[:4096])
        charset = m.group(1).decode() if m else "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _inflate(raw: bytes, encoding: str) -> bytes:
    """gzip·deflate 응답 풀기 (잘린 응답도 푼 데까지, 풀린 크기는 MAX_BYTES 까지)."""
    if encoding not in ("gzip", "x-gzip", "deflate"):
        return raw
    for wbits in ((16 + zlib.MAX_WBITS,) if "gzip" in encoding else (zlib.MAX_WBITS, -zlib.MAX_WBITS)):
        try:
            return zlib.decompressobj(wbits).decompress(raw, MAX_BYTES)
        except zlib.error:
            continue
    return b""


def _http_get(url: str) -> tuple[int, str, str]:
    """(HTTP 상태, 최종 주소, HTML). 연결 실패는 상태 0. 압축 전송을 받는다 (느린 회선에서 받는 양을 줄인다)."""
    try:  # 한글 도메인·주소 (www.병원.com) 은 punycode·퍼센트 인코딩으로
        u = urllib.parse.urlsplit(url)
        url = urllib.parse.urlunsplit((u.scheme, u.netloc.encode("idna").decode(), urllib.parse.quote(u.path, safe="/%:@!$&'()*+,;=~"),
                                       urllib.parse.quote(u.query, safe="=&%/:?@!$'()*+,;~"), ""))
    except (UnicodeError, ValueError):
        return 0, url, ""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.8",
                                               "Accept-Language": "ko,en;q=0.8", "Accept-Encoding": "gzip, deflate"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = _inflate(resp.read(MAX_BYTES), (resp.headers.get("Content-Encoding") or "").strip().lower())
            return resp.status, resp.geturl(), _decode(raw, resp.headers.get_content_charset())
    except urllib.error.HTTPError as e:
        return e.code, url, ""
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return 0, url, ""


_fetch = _http_get
_sleep = time.sleep


def set_fetcher(fn=None) -> None:
    """테스트용: 페이지 받기 함수를 바꾼다 (None 이면 기본)."""
    global _fetch
    _fetch = fn or _http_get


# ---------------- 정규화 ----------------

def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def norm_phone(text: str) -> str:
    """국내 번호 숫자만 ("+82-02-6241-0001" → "0262410001"). 대표번호(1588-xxxx)는 8자리 그대로."""
    d = re.sub(r"\D", "", text or "")
    if d.startswith("82"):
        d = d[2:]
    if len(d) == 8 and d[:2] in ("15", "16", "18"):
        return d
    if d and not d.startswith("0"):
        d = "0" + d
    return d if 9 <= len(d) <= 11 else ""


AREA_CODE = {"서울": "02", "경기": "031", "인천": "032", "강원": "033", "충남": "041", "대전": "042", "충북": "043",
             "부산": "051", "울산": "052", "대구": "053", "경남": "055", "전남": "061", "전남광주": "062", "전북": "063",
             "경북": "054", "제주": "064", "세종시": "044"}


def phone_in_region(raw: str, sido: str) -> bool:
    """그 지역 유선번호인가. 지역번호가 없는 번호(대표·인터넷·8자리)는 판단하지 않고 그대로 통과시킨다."""
    d = norm_phone(raw)
    code = AREA_CODE.get(sido)
    if not (d and code) or len(d) < 9 or not re.fullmatch(r"0[2-6][0-9]?", d[:3] if d[1] != "2" else d[:2]):
        return True
    return d.startswith(code)


def phone_link(raw: str) -> tuple[str, str] | None:
    """(tel: 주소, 표시 글자). 휴대전화(010)로 보이는 번호는 내지 않는다 (개인 번호일 수 있다)."""
    d = norm_phone(raw)
    if not d or d.startswith("01"):
        return None
    if len(d) == 8:
        return f"tel:+82{d}", f"+82 {d[:4]}-{d[4:]}"
    rest = d[1:]
    area = "2" if rest.startswith("2") else rest[:2]
    body = rest[len(area):]
    return f"tel:+82{rest}", f"+82 {area}-{body[:-4]}-{body[-4:]}"


def host_of(url: str) -> str:
    u = url if "://" in url else "http://" + url
    try:
        h = re.sub(r"^(?:www|m)\.", "", (urllib.parse.urlparse(u).hostname or "").lower())
        return h.encode("idna").decode() if h and not h.isascii() else h  # 한글 도메인 = 넘어간 punycode 주소와 같은 곳
    except (ValueError, UnicodeError):  # 깨진 주소 (예: 잘못된 IPv6 표기)
        return ""


def site_key(url: str) -> str:
    """홈페이지 비교 키: 도메인, 계정형 플랫폼(블로그·인스타그램 등)은 도메인/계정."""
    if not url:
        return ""
    h = host_of(url)
    if "." not in h:
        return ""
    if h in ACCOUNT_HOSTS:
        seg = urllib.parse.urlparse(url if "://" in url else "http://" + url).path.strip("/").split("/")[0].lower()
        return f"{h}/{seg}" if seg else ""
    return h


def _same_site(url: str, home_host: str) -> bool:
    h = host_of(url)
    return bool(h) and (h == home_host or h.endswith("." + home_host) or home_host.endswith("." + h))


# ---------------- 도로명 주소 대조 (영문 ↔ 한글) ----------------

_CHO = ["g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s", "ss", "", "j", "jj", "ch", "k", "t", "p", "h"]
_JUNG = ["a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae", "oe", "yo", "u", "wo", "we", "wi", "yu", "eu", "ui", "i"]
_JONG = ["", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "l", "l", "l", "p", "l", "m", "p", "p", "t", "t", "ng", "t", "t", "k", "t", "p", "t"]
_LIAISON = {1: "g", 2: "kk", 4: "n", 7: "d", 8: "r", 16: "m", 17: "b", 19: "s", 20: "ss", 22: "j", 23: "ch", 24: "k", 25: "t", 26: "p"}


def romanize(text: str) -> str:
    """국어의 로마자 표기법 (소문자, 기호 없음). 주소 대조용이라 흔한 규칙만: 받침 이어 읽기, ㄴㄹ→ll, 비음화."""
    syl: list = []
    for ch in text:
        code = ord(ch) - 0xAC00
        syl.append((code // 588, (code % 588) // 28, code % 28) if 0 <= code < 11172 else ch)
    out = []
    for i, s in enumerate(syl):
        if isinstance(s, str):
            out.append(s.lower())
            continue
        cho, jung, jong = s
        prev = syl[i - 1] if i and not isinstance(syl[i - 1], str) else None
        nxt = syl[i + 1] if i + 1 < len(syl) and not isinstance(syl[i + 1], str) else None
        c = _CHO[cho]
        if prev:
            pj = prev[2]
            if cho == 11 and pj in _LIAISON:
                c = _LIAISON[pj]
            elif cho == 5 and pj in (4, 8):
                c = "l"
            elif cho == 5 and pj in (1, 16, 17, 21):
                c = "n"
            elif cho == 2 and pj == 8:
                c = "l"
        j = _JONG[jong]
        if nxt:
            if nxt[0] == 11 and jong in _LIAISON:
                j = ""
            elif jong == 4 and nxt[0] == 5:
                j = "l"
            elif jong in (1, 2, 3, 9, 24) and nxt[0] in (2, 5, 6):
                j = "ng"
            elif jong in (14, 17, 18, 26) and nxt[0] in (2, 5, 6):
                j = "m"
            elif jong in (7, 19, 20, 22, 23, 25, 27) and nxt[0] in (2, 6):
                j = "n"
        out.append(c + _JUNG[jung] + j)
    return "".join(out)


SIDO_KO = {"서울": "seoul", "부산": "busan", "대구": "daegu", "인천": "incheon", "광주": "gwangju", "대전": "daejeon",
           "울산": "ulsan", "세종": "sejong", "경기": "gyeonggi", "강원": "gangwon", "충북": "chungbuk", "충청북": "chungbuk",
           "충남": "chungnam", "충청남": "chungnam", "전북": "jeonbuk", "전라북": "jeonbuk", "전남": "jeonnam", "전라남": "jeonnam",
           "경북": "gyeongbuk", "경상북": "gyeongbuk", "경남": "gyeongnam", "경상남": "gyeongnam", "제주": "jeju"}
SIDO_EN = [("chungcheongbuk", "chungbuk"), ("chungcheongnam", "chungnam"), ("jeollabuk", "jeonbuk"), ("jeollanam", "jeonnam"),
           ("gyeongsangbuk", "gyeongbuk"), ("gyeongsangnam", "gyeongnam"),
           *((v, v) for v in ("seoul", "busan", "daegu", "incheon", "gwangju", "daejeon", "ulsan", "sejong", "gyeonggi",
                              "gangwon", "chungbuk", "chungnam", "jeonbuk", "jeonnam", "gyeongbuk", "gyeongnam", "jeju"))]
KO_ROAD = re.compile(r"(?P<name>[가-힣]+?)(?P<suf>대로|로|길)(?:(?P<n>\d+)(?P<suf2>번길|길))?\s*(?P<num>\d+)")
EN_ROAD = re.compile(r"([a-z]+(?:-[a-z]+)*-(?:daero|ro|gil))(?:\s*(\d+)\s*-?\s*(beon-?gil|gil))?")
KO_SUFFIX = {"대로": "daero", "로": "ro", "길": "gil", "번길": "beongil"}


def sido_ko(name: str) -> str:
    return next((v for k, v in SIDO_KO.items() if (name or "").startswith(k)), "")


def sido_en(area: str) -> str:
    a = re.sub(r"[^a-z]", "", (area or "").lower())
    return next((v for k, v in SIDO_EN if a.startswith(k)), "")


def address_key_ko(addr: str, sido: str) -> str:
    m = KO_ROAD.search(addr or "")
    s = sido_ko(sido) or sido_ko(addr)
    if not m or not s:
        return ""
    road = romanize(m["name"]) + KO_SUFFIX[m["suf"]] + ((m["n"] + KO_SUFFIX[m["suf2"]]) if m["n"] else "")
    return f"{s}|{road}|{m['num']}"


def address_key_en(addr: str, region: str) -> str:
    text = re.sub(r"\s+", " ", (addr or "").lower())
    m = EN_ROAD.search(text)
    s = sido_en(region) or sido_en(text.split(",")[-2] if text.count(",") >= 1 else "")
    if not m or not s:
        return ""
    after = re.match(r"\s*,?\s*(\d+)(?:-\d+)?\b(?!\s*-?\s*(?:beon|gil))", text[m.end():])
    before = re.search(r"(\d+)(?:-\d+)?\s*,?\s*$", text[:m.start()])
    num = (after or before)[1] if (after or before) else ""
    road = re.sub(r"[^a-z0-9]", "", "".join(x or "" for x in m.groups()))
    return f"{s}|{road}|{num}" if num else ""


def district_en(addr: str) -> str:
    m = re.search(r"\b([A-Za-z]+(?:-[a-z]+)*-(?:gu|si|gun))\b", addr or "", re.I)
    return m[1][0].upper() + m[1][1:].lower() if m else ""


# ---------------- 등록 목록 ----------------

def _section(chunk: str, title: str) -> str:
    m = re.search(re.escape(title) + r"</h5>\s*<ul[^>]*>(.*?)</ul>", chunk, re.S)
    return m[1] if m else ""


def _text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_registry(page: str) -> list[dict]:
    """메디컬코리아 등록 병원·유치업자 목록 한 쪽 → 행. (대표자 이름 같은 개인 정보는 이 목록에 없고 받지도 않는다.)"""
    rows = []
    for chunk in page.split('<div class="top">')[1:]:
        no = re.search(r'<span class="number">([^<]+)</span>', chunk)
        if not no:
            continue
        name = re.search(r'<span class="title">([^<]*)</span>', chunk)
        area = re.search(r'<span class="area">([^<]*)</span>', chunk)
        sites = [html.unescape(u).strip() for u in re.findall(r'href="([^"]+)"', _section(chunk, "Website and SNS Url"))]
        center = _section(chunk, "International Healthcare Center")
        email = re.search(r'mailto:([^"]+)"', center)
        tel = re.search(r"<strong>Tel</strong>\s*([^<]+)", center)
        rows.append({"no": _text(no[1]), "name_en": _text(name[1]) if name else "", "region": _text(area[1]) if area else "",
                     "websites": [u for u in sites if u.lower().startswith(("http://", "https://"))],
                     "address": _text(re.sub(r"<a\b.*?</a>", "", _section(chunk, "Address"), flags=re.S)),
                     "email": html.unescape(email[1]).strip() if email else "", "tel": _text(tel[1]) if tel else "",
                     "type": _text(_section(chunk, "Hospital Type"))})
    return rows


def _get_retry(url: str) -> str:
    status = 0
    for wait in (10, 30, 60, 0):  # 느린 회선 — 끊겨도 기다렸다 다시
        status, _, page = _fetch(url)
        if status == 200 and page:
            return page
        _sleep(wait)
    raise ContactError(f"등록 목록을 읽지 못했습니다: {url} (상태 {status}) — 다시 실행하면 받은 쪽 다음부터 이어서 받습니다")


def pages_dir() -> Path:
    return data_dir() / "pages"


def crawl(url: str, keep=None) -> tuple[list, str]:
    """목록 전체 (?curPage=N, 쪽마다 6곳, 1초에 1쪽). 받은 쪽은 바로 pages/ 에 저장해 회선이 끊겨도 다시 돌리면
    이어서 받는다 (이틀 지난 쪽은 다시 받음). keep: 쪽마다 저장할 형태 (유치업자는 해시만 — 개인 번호·이메일을 남기지 않는다)."""
    cache = pages_dir() / url.rstrip("/").rsplit("/", 1)[-1]
    keep = keep or (lambda rows: rows)

    def get(n: int) -> dict:
        f = cache / f"{n}.json"
        if f.exists() and (time.time() - f.stat().st_mtime) < 2 * 86400:
            return load_json(f)
        page = _get_retry(url if n == 1 else f"{url}?curPage={n}")
        last = re.search(r'curPage=(\d+)" title="Last"', page)
        as_of = re.search(r"Updated as of\s*([^<]+?)\.?\s*<", page)
        item = {"last": int(last[1]) if last else 1, "as_of": as_of[1].strip() if as_of else "", "rows": keep(parse_registry(page))}
        save_json(f, item)
        return item

    first = get(1)
    items = [first["rows"]]
    for n in range(2, first["last"] + 1):
        if not (cache / f"{n}.json").exists():
            _sleep(DELAY)
        items.append(get(n)["rows"])
    return items, first["as_of"]


def _facilitator_page(rows: list[dict]) -> dict:
    return {"nos": [r["no"] for r in rows], "hashes": facilitator_hashes(rows)}


def _guard(what: str, new: int, old: int) -> None:
    if not new or (old and new < old * DROP_GUARD):
        raise ContactError(f"{what} {new}곳 — 지난번 {old}곳보다 크게 줄어 갱신하지 않았습니다 (페이지 구조가 바뀌었는지 확인)")


def facilitator_hashes(rows: list[dict]) -> list[str]:
    """유치업자(대행업체) 제외용 — 비교용 해시만 저장한다 (이름·주소·원래 번호는 남기지 않는다)."""
    keys = {_h("p:" + p) for r in rows if (p := norm_phone(r.get("tel", "")))}
    keys |= {_h("e:" + r["email"].lower()) for r in rows if r.get("email")}
    keys |= {_h("s:" + k) for r in rows for u in r.get("websites", []) if (k := site_key(u))}
    return sorted(keys)


def refresh_registry() -> dict:
    pages, as_of = crawl(REGISTRY)
    hospitals = list({r["no"]: r for rows in pages for r in rows}.values())
    fpages, _ = crawl(FACILITATORS, _facilitator_page)
    facilitators = {no for p in fpages for no in p["nos"]}
    old = load_json(registry_file()) if registry_file().exists() else {}
    _guard("등록 병원", len(hospitals), len(old.get("hospitals", [])))
    _guard("등록 유치업자", len(facilitators), old.get("facilitator_count", 0))
    data = {"fetched_at": now_iso(), "as_of": as_of, "hospitals": hospitals, "facilitator_count": len(facilitators),
            "facilitators": sorted({h for p in fpages for h in p["hashes"]})}
    save_json(registry_file(), data)
    shutil.rmtree(pages_dir(), ignore_errors=True)
    return data


HIRA_ROWS = 100  # 느린 회선에서 500건 응답이 30초 제한을 넘었다 (2026-11-30) — 작게 나눠 받는다


def _hira_page(params: dict) -> dict:
    """심평원 한 쪽 — 시간 초과는 기다렸다 다시 (세 번)."""
    for wait in (10, 30, 0):
        try:
            return clinics._get(params)
        except clinics.ClinicDataError:
            if not wait:
                raise
            _sleep(wait)
    raise AssertionError("unreachable")


def refresh_hira() -> dict:
    """심평원 전국 피부과·성형외과 진료 기관 (매칭·진료과목용)."""
    if not clinics.configured():
        raise ContactError("DATA_GO_KR_KEY 가 없습니다 (공공데이터포털 병원정보서비스 인증키)")
    rows: dict[str, dict] = {}
    for code in SUBJECTS:
        page = 1
        while True:
            body = _hira_page({"pageNo": page, "numOfRows": HIRA_ROWS, "dgsbjtCd": code})
            items = body.get("items") if isinstance(body.get("items"), dict) else {}
            batch = items.get("item") or []
            for r in [batch] if isinstance(batch, dict) else batch:
                c = {"name": r.get("yadmNm", ""), "addr": r.get("addr", "")}
                row = rows.setdefault(clinics.clinic_id(c), {
                    **c, "type": r.get("clCdNm", ""), "tel": r.get("telno") or "", "url": r.get("hospUrl") or "",
                    "sido": r.get("sidoCdNm") or "", "district": " ".join(x for x in (r.get("sgguCdNm"), r.get("emdongNm")) if x),
                    "doctors": clinics.doctor_counts(r), "subjects": []})
                if code not in row["subjects"]:
                    row["subjects"].append(code)
            if page * HIRA_ROWS >= int(body.get("totalCount") or 0) or not batch:
                break
            page += 1
    old = load_json(hira_file()).get("rows", {}) if hira_file().exists() else {}
    _guard("심평원 피부과·성형외과", len(rows), len(old))
    save_json(hira_file(), {"fetched_at": now_iso(), "rows": rows})
    return rows


KO_REGISTRY_DOCS = "https://infuser.odcloud.kr/oas/docs?namespace=3050000/v1"
KO_REGISTRY_API = "https://api.odcloud.kr/api"


def ko_registry_file() -> Path:
    return data_dir() / "registry_ko.json"


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=90) as resp:
        return json.loads(resp.read().decode())


def refresh_ko_registry(get=None) -> dict:
    """공공데이터포털 "외국인환자 유치기관 현황"(3050000, 해마다 7월 기준) — 등록 의료기관의 한글 상호명·시도 (매칭 보조 근거).
    목록 기준일이 그대로면 받지 않는다. 대표자명은 받자마자 버리고 유치사업자 행은 남기지 않는다 (개인정보 — 2026-12-07)."""
    get = get or _get_json
    if not clinics.configured():
        raise ContactError("DATA_GO_KR_KEY 가 없습니다 (공공데이터포털 인증키)")
    paths = get(KO_REGISTRY_DOCS).get("paths", {})

    def stamp(p: str) -> str:
        m = re.search(r"(\d{8})\s*$", (paths[p].get("get") or {}).get("summary", ""))
        return m[1] if m else ""

    if not paths:
        raise ContactError("한글 등록 명단 목록을 읽지 못했습니다")
    latest = max(paths, key=stamp)
    old = load_json(ko_registry_file()) if ko_registry_file().exists() else {}
    if old.get("as_of") and old["as_of"] == stamp(latest):
        return old
    rows, page = [], 1
    while True:
        query = urllib.parse.urlencode({"page": page, "perPage": 1000, "serviceKey": os.environ["DATA_GO_KR_KEY"]})
        body = get(f"{KO_REGISTRY_API}{latest}?{query}")
        batch = body.get("data") or []
        rows += [{"name": r["상호명"].strip(), "region": (r.get("지역") or "").strip()} for r in batch
                 if r.get("기관구분") != "유치사업자" and (r.get("상호명") or "").strip()]
        if page * 1000 >= int(body.get("totalCount") or 0) or not batch:
            break
        page += 1
    _guard("한글 등록 명단", len(rows), old.get("count", 0))
    data = {"fetched_at": now_iso(), "as_of": stamp(latest), "count": len(rows), "rows": rows}
    save_json(ko_registry_file(), data)
    return data


def _ko_refresh_line() -> str:
    """월간 갱신에서 — 실패해도 지난 명단으로 계속 (보조 근거라 갱신 전체를 멈추지 않는다)."""
    try:
        data = refresh_ko_registry()
        return f"한글 등록 명단: 기준 {data['as_of']} · {data['count']}곳"
    except Exception as e:  # noqa: BLE001
        log.warning("한글 등록 명단 갱신 실패: %s", e)
        return f"한글 등록 명단 갱신 실패 — 지난 명단으로 매칭 ({str(e)[:120]})"


# ---------------- 매칭 ----------------

def hira_index(rows: dict[str, dict], ko: dict | None = None) -> dict:
    """근거별 색인 + registered: 한글 등록 명단에 같은 이름·시도로 있는 심평원 기관 (명단 지역 "광주"·"세종" 은
    심평원 "전남광주"·"세종시" 안에 들어 있어 포함 여부로 맞춘다)."""
    idx: dict = {"domain": defaultdict(set), "phone": defaultdict(set), "address": defaultdict(set)}
    for cid, r in rows.items():
        for signal, key in (("domain", site_key(r.get("url", ""))), ("phone", norm_phone(r.get("tel", ""))),
                            ("address", address_key_ko(r.get("addr", ""), r.get("sido", "")))):
            if key:
                idx[signal][key].add(cid)
    names: dict[str, set] = defaultdict(set)
    for r in (ko or {}).get("rows", []):
        names[re.sub(r"\s", "", r["name"])].add(r.get("region", ""))
    idx["name"] = {cid: r.get("name", "") for cid, r in rows.items()}
    idx["addr"] = {cid: address_key_ko(r.get("addr", ""), r.get("sido", "")) for cid, r in rows.items()}
    idx["registered"] = {cid for cid, r in rows.items()
                         if any(not g or g in r.get("sido", "") for g in names.get(re.sub(r"\s", "", r.get("name", "")), ()))}
    return idx


NAME_MIN = 0.75  # 2026-12-07 첫 표본: 틀린 12곳은 모두 0.5 이하, 맞는 곳 중 이름이 같은 소리인 곳은 0.89~1.0
NAME_SOUND_MIN = 0.65  # 2026-12-08 표본: 주소만 맞고 이름이 틀린 곳은 0.62 이하, 맞는 곳은 0.67 이상
_DENTAL_EN = re.compile(r"\bdental\b", re.I)
_NAME_EN = re.compile(r"plastic|surgery|dermatolog\w*|clinic|medical|hospital|aesthetic|skin|cent(?:er|re)|\bthe\b|\bof\b|\band\b|"
                      r"obstetrics|gynecology|women'?s|\beye\b|spine|dental|anesthesiology|seoul|gangnam|busan|jeju|branch", re.I)
_NAME_KO = re.compile(r"성형외과|피부과|의원|병원|클리닉|산부인과|여성|안과|치과|강남|부산|서울|제주")


def _skeleton(text: str) -> str:
    """이름 소리 뼈대 — 자음만, 표기가 흔들리는 짝(r/l, f/p, v/b, z/j)은 하나로."""
    text = re.sub(r"[^a-z]", "", text.lower()).translate(str.maketrans("rfvz", "lpbj"))
    return re.sub(r"[aeiouyw]", "", text)


def _name_parts(name_en: str, name_ko: str) -> tuple[str, str]:
    """비교할 두 글자열 — 진료과·지역 같은 흔한 말과 지점 이름은 빼고 한글은 로마자로."""
    branch = re.search(r"\s+(\S+)점$", name_ko)   # "○○의원 강서점" → 지점 이름은 양쪽에서 뺀다
    if branch:
        name_ko = name_ko[:branch.start()]
        name_en = re.sub(re.escape(romanize(branch[1])), " ", name_en, flags=re.I)
    return (re.sub(r"[^a-z]", "", _NAME_EN.sub(" ", name_en).lower()),
            re.sub(r"[^a-z]", "", romanize(_NAME_KO.sub("", re.sub(r"\s", "", name_ko))).lower()))


def name_similarity(name_en: str, name_ko: str) -> float:
    """영문 등록 이름 ↔ 한글 이름(로마자)의 비슷한 정도 0~1 (자음 뼈대)."""
    en, ko = (_skeleton(s) for s in _name_parts(name_en, name_ko))
    return difflib.SequenceMatcher(None, en, ko).ratio() if en and ko else 0.0


def name_sound(name_en: str, name_ko: str) -> float:
    """모음까지 넣은 소리의 비슷한 정도 0~1 — 뼈대만 보면 짧은 이름이 우연히 1.0 이 된다 (snow ↔ 샤인)."""
    en, ko = _name_parts(name_en, name_ko)
    return difflib.SequenceMatcher(None, en, ko).ratio() if en and ko else 0.0


def name_only_certain(name_en: str, name_ko: str) -> bool:
    """근거가 주소 하나뿐일 때 이름만으로 같은 기관으로 볼 수 있는가 (2026-12-08 표본 30곳 중 틀린 곳의 기준).
    같은 건물에 병원이 여럿이라 뼈대 0.75 로는 모자란다 — 모음까지 같은 소리여야 하고, 심평원 자료에 없는
    치과를 영문 이름이 가리키면 그 후보는 같은 건물의 다른 병원이다."""
    if name_similarity(name_en, name_ko) < NAME_MIN or name_sound(name_en, name_ko) < NAME_SOUND_MIN:
        return False
    return not (_DENTAL_EN.search(name_en) and "치과" not in name_ko)


def match(reg: dict, idx: dict) -> dict:
    """등록 기관 → 심평원 기관. 서로 다른 근거 2개 이상이 한 곳을 가리키면 certain, 근거 1개로 한 곳이면 weak,
    여러 곳이면 multiple, 없으면 none. certain 만 진료과목·한글 이름을 붙인다 (잘못 맞추면 다른 병원 채널이 붙는다).
    후보 중 영문 이름과 한글 이름이 같은 소리인 곳이 딱 하나면 근거 하나만 맞아도 certain (signals 에 name, 2026-12-08
    운영자 결정 — match_name 층으로 따로 검증한다). 전화·도메인이 맞은 후보는 뼈대만(name_similarity), 주소 하나만
    맞은 후보는 더 엄한 기준(name_only_certain) — 같은 건물의 다른 병원을 고르기 쉽다.
    weak·multiple 이라도 후보 중 한글 등록 명단에 있는 곳이 딱 하나면 그곳으로 certain (signals 에 ko_registry —
    이름·시도만 보는 근거라 match_ko 층으로 따로 검증한다, 2026-12-07). 단 그 후보가 전화·도메인으로 맞았거나, 주소로만
    맞았으면 영문 이름과 한글 이름이 비슷해야 한다(name) — 첫 표본에서 주소+명단은 같은 건물의 다른 피부과·성형외과를
    고른 경우가 많았다(심평원 자료가 피부과·성형외과뿐이라 실제 병원(안과·치과 등)은 후보에 없다, 30곳 중 12곳 틀림)."""
    keys = {"domain": [site_key(u) for u in reg.get("websites", [])], "phone": [norm_phone(reg.get("tel", ""))],
            "address": [address_key_en(reg.get("address", ""), reg.get("region", ""))]}
    votes: dict[str, set] = defaultdict(set)
    for signal, ks in keys.items():
        for k in ks:
            for cid in idx[signal].get(k, ()) if k else ():
                votes[cid].add(signal)
    strong = sorted(c for c, s in votes.items() if len(s) >= 2)
    if len(strong) == 1:
        return {"status": "certain", "hira": strong[0], "signals": sorted(votes[strong[0]])}
    cands = strong or sorted(votes)
    name_en = reg.get("name_en", "")
    like = [c for c in cands if name_similarity(name_en, idx["name"].get(c, "")) >= NAME_MIN]
    ko = [c for c in cands if c in idx.get("registered", ()) and (votes[c] & {"phone", "domain"} or c in like)]
    if len(ko) == 1:
        c = ko[0]
        return {"status": "certain", "hira": c, "signals": sorted(votes[c] | {"ko_registry"} | ({"name"} if c in like else set()))}
    # 주소가 양쪽에 다 있는데 다르면 이름이 같아도 다른 곳이다 (대표번호 1544·1899 를 지점이 같이 쓴다 — 2026-12-08 표본)
    addr_en = keys["address"][0]
    named = [c for c in like if not (addr_en and idx["addr"].get(c) and idx["addr"][c] != addr_en)
             and (votes[c] & {"phone", "domain"} or name_only_certain(name_en, idx["name"].get(c, "")))]
    if len(named) == 1:
        return {"status": "certain", "hira": named[0], "signals": sorted(votes[named[0]] | {"name"})}
    if not strong and len(votes) == 1:
        (cid, signals), = votes.items()
        return {"status": "weak", "hira": cid, "signals": sorted(signals)}
    return {"status": "multiple", "candidates": (strong or sorted(votes))[:5]} if votes else {"status": "none"}


# ---------------- 병원 사이트에서 채널 찾기 ----------------

def classify(url: str) -> tuple[str, str] | None:
    """(종류, 정규 주소) — 앱 대화·네이버 예약·SNS 주소만. 아니면 None."""
    for kind, pattern, canon in CHANNEL_URLS:
        if (m := pattern.match((url or "").strip())) and (u := canon(m)):
            return kind, u
    return None


def _role(kind: str, context: str) -> str:
    if kind == "naver_booking":
        return "booking"
    if kind in ("instagram", "wechat"):
        return "sns"
    if kind in MESSENGERS and NAVER_ONLY.search(context or "") and not MESSENGER_WORDS.search(context or ""):
        return "consult"  # 옆의 '네이버 예약' 글자를 앱 대화 예약으로 읽지 않는다
    return "booking" if BOOK_WORDS.search(context or "") else "consult"   # 애매하면 상담 (과장하지 않는 쪽)


class _Page(HTMLParser):
    """링크(글자·그림 설명 포함)·클릭 속성의 주소·본문 글자·입력 칸이 있는 폼."""

    SKIP = ("script", "style", "noscript", "template")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict] = []
        self.attr_links: list[tuple[str, str]] = []
        self.text: list[str] = []
        self.fields = 0
        self.title = ""
        self._a: dict | None = None
        self._skip = self._form = 0
        self._in_title = False

    def _close_a(self) -> None:
        if self._a is not None:
            self._a["text"] = " ".join(t.strip() for t in self._a["text"] if t and t.strip())
            self.anchors.append(self._a)
            self._a = None

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag in self.SKIP:
            self._skip += 1
            return
        if tag == "title":
            self._in_title = True
        if tag == "form":
            self._form += 1
        if self._form and (tag == "textarea" or (tag == "input" and a.get("type", "").lower() in ("tel", "email", "date"))):
            self.fields += 1
        context = " ".join(a.get(k, "") for k in ("title", "aria-label", "alt"))
        urls = [u for k, v in a.items() if k.startswith(("on", "data-")) for u in URL_IN_TEXT.findall(v)]
        if tag == "a":
            self._close_a()
            self._a = {"href": a.get("href", ""), "text": [context], "urls": urls}
        elif tag == "img" and self._a is not None:
            self._a["text"].append(a.get("alt", ""))
        elif urls:
            self.attr_links += [(u, context) for u in urls]

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "form":
            self._form = max(0, self._form - 1)
        elif tag == "a":
            self._close_a()

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        if self._a is not None:
            self._a["text"].append(data)
        else:
            self.text.append(data)


def site_terms() -> dict[str, list[str]]:
    return {pid: [str(t).lower() for t in p.get("site_terms") or []]
            for pid, p in (load_yaml("procedures.yaml").get("procedures") or {}).items() if p.get("site_terms")}


def procedures_in(text: str, terms: dict[str, list[str]]) -> dict[str, str]:
    """{시술 id: 찾은 용어} — 한글은 글자 그대로, 영어는 단어 단위로."""
    low = re.sub(r"\s+", " ", (text or "").lower())
    found = {}
    for pid, words in terms.items():
        for w in words:
            hit = (w in low) if re.search(r"[가-힣]", w) else re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", low)
            if hit:
                found[pid] = w
                break
    return found


def analyze_page(page: str, url: str, home_host: str, terms: dict[str, list[str]]) -> dict:
    p = _Page()
    try:
        p.feed(page)
        p.close()
    except Exception as e:  # noqa: BLE001 — 깨진 HTML 도 찾은 데까지는 쓴다
        log.debug("HTML 해석 중단 %s: %s", url, e)
    p._close_a()
    found: dict[str, dict] = {}

    def add(raw: str, context: str, how: str) -> None:
        if not (c := classify(raw)):
            return
        kind, canon = c
        role = _role(kind, context)
        old = found.get(canon)
        if not old or (role == "booking" and old["role"] == "consult"):
            found[canon] = {"type": kind, "url": canon, "role": role, "found_on": url, "how": how, "context": (context or "")[:80]}

    internal = []
    for a in p.anchors:
        try:
            href = urllib.parse.urljoin(url, a["href"].strip())
        except ValueError:
            continue
        for u in [href] + a["urls"]:
            add(u, a["text"], "link")
        if href.startswith(("http://", "https://")) and _same_site(href, home_host):
            internal.append((href.split("#")[0], a["text"]))
    for u, context in p.attr_links:
        add(u, context, "attr")
    for kind, pattern, _ in CHANNEL_URLS:  # 스크립트 안 주소 (떠 있는 상담 버튼 등) — 글자가 없으니 상담으로
        for m in pattern.finditer(page.replace("\\/", "/")):  # JSON 안의 이스케이프된 주소 (https:\/\/...)
            if (c := classify(m[0])) and c[1] not in found:
                add(m[0], "", "script")
    for m in KAKAO_SDK_ID.finditer(page):  # Kakao.Channel.chat({channelPublicId: '_abc'}) 같은 SDK 버튼
        if (u := f"https://pf.kakao.com/{m[1]}") not in found:
            add(u, "", "script")
    for m in KAKAO_PAGE_IN_SCRIPT.finditer(page):  # 버튼 스크립트가 여는 카카오 안내 페이지 (window.open(".../kakao.open.php"))
        href = urllib.parse.urljoin(url, m[1])
        if _same_site(href, home_host):
            internal.append((href, ""))
    text = " ".join(p.text) + " " + " ".join(t for _, t in internal)  # 외부 링크 글자·그림 설명(배너)은 세지 않는다
    return {"channels": list(found.values()), "internal": internal, "procedures": procedures_in(text, terms),
            "form": p.fields > 0, "title": re.sub(r"\s+", " ", p.title).strip()}


def _robots(url: str) -> urllib.robotparser.RobotFileParser:
    parts = urllib.parse.urlparse(url)
    status, _, text = _fetch(f"{parts.scheme}://{parts.netloc}/robots.txt")
    rp = urllib.robotparser.RobotFileParser()
    if status in (401, 403):
        rp.disallow_all = True
    elif status == 200:
        rp.parse(text.splitlines())
    else:
        rp.allow_all = True
    return rp


def _follow(internal: list[tuple[str, str]], home: str) -> list[tuple[str, str]]:
    """더 읽을 같은 사이트 페이지: 예약 → 상담 → 영문·외국인 순으로 최대 MAX_PAGES 개."""
    picked: list[tuple[str, str]] = []
    for words in (KAKAO_PAGE, BOOK_WORDS, CONSULT_WORDS, FOREIGN_WORDS):
        for href, text in internal:
            if len(picked) >= MAX_PAGES:
                return picked
            path = urllib.parse.unquote(urllib.parse.urlparse(href).path + "?" + urllib.parse.urlparse(href).query)
            if (href.rstrip("/") != home.rstrip("/") and href not in (h for h, _ in picked)
                    and not re.search(r"\.(pdf|jpe?g|png|gif|zip|hwp|docx?)$", href, re.I)
                    and (words.search(path) if words is KAKAO_PAGE else (words.search(text) or words.search(path)))
                    and (words is FOREIGN_WORDS or not NOT_CONTACT.search(text + " " + path))):  # 가맹·모델 문의로 자리를 쓰지 않게
                picked.append((href, text))
    return picked


def collect_site(url: str, terms: dict[str, list[str]] | None = None) -> dict:
    """병원 공식 사이트 첫 화면 + 예약·상담·영문 페이지 최대 3개에서 채널과 미용 시술 근거를 찾는다."""
    terms = site_terms() if terms is None else terms
    out = {"url": url, "final_url": url, "status": "ok", "flags": [], "channels": [], "procedures": {}, "pages": []}
    home_host = host_of(url)
    if site_key(url) and host_of(url) in ACCOUNT_HOSTS or home_host.endswith((".tistory.com", ".blog.me")):
        out["flags"].append("blog_only")
    rp = _robots(url)
    if not rp.can_fetch(USER_AGENT, url):
        out["status"] = "robots"
        return out
    _sleep(DELAY)
    status, final, page = _fetch(url)
    out["http"] = status
    if status != 200 or not page:
        out["status"] = "site_down"
        return out
    if len(page) < 3000 and (rd := REDIRECT.search(re.sub(r"<!--.*?-->", "", page, flags=re.S))):
        target = urllib.parse.urljoin(final, rd[1] or rd[2])   # 내용 없이 다른 주소로 넘기기만 하는 첫 화면은 한 번 따라간다
        trp = rp if _same_site(target, home_host) else _robots(target)
        if target.startswith(("http://", "https://")) and trp.can_fetch(USER_AGENT, target):
            _sleep(DELAY)
            st, fin, sub = _fetch(target)
            if st == 200 and sub:
                final, page, rp = fin, sub, trp
    out["final_url"] = final
    if not _same_site(final, home_host):
        out["flags"].append("redirect_offsite")
        home_host = host_of(final)
    if (fm := FRAME_SRC.search(page)) and _same_site(src := urllib.parse.urljoin(final, fm[1]), home_host) and rp.can_fetch(USER_AGENT, src):
        _sleep(DELAY)  # 프레임셋 첫 화면 — 내용은 프레임 안에 있다
        st, fin, sub = _fetch(src)
        if st == 200 and sub:
            final, page = fin, sub
    pages = [(final, analyze_page(page, final, home_host, terms))]
    for href, text in _follow(pages[0][1]["internal"], final):
        if not rp.can_fetch(USER_AGENT, href):
            continue
        _sleep(DELAY)
        st, fin, sub = _fetch(href)
        if st == 200 and sub:
            info = analyze_page(sub, fin, home_host, terms)
            info["link_text"] = text
            pages.append((fin, info))
    channels: dict[str, dict] = {}
    for i, (purl, info) in enumerate(pages):
        out["pages"].append(purl)
        for pid, term in info["procedures"].items():
            out["procedures"].setdefault(pid, {"term": term, "page": purl})
        for c in info["channels"]:
            if c["url"] not in channels or (c["role"] == "booking" and channels[c["url"]]["role"] == "consult"):
                channels[c["url"]] = c
        link = urllib.parse.unquote(" ".join([urllib.parse.urlparse(purl).path, info.get("link_text", "")]))
        if (i and info["form"] and (BOOK_WORDS.search(link) or CONSULT_WORDS.search(link))  # 예약·상담 링크로 간 입력 칸 있는 페이지
                and not NOT_CONTACT.search(link) and not ERROR_TITLE.search(info["title"])):
            words = " ".join([purl, info.get("link_text", ""), info["title"]])
            kind = "site_booking" if BOOK_WORDS.search(urllib.parse.unquote(words)) else "site_form"
            channels.setdefault(purl, {"type": kind, "url": purl, "role": "booking" if kind == "site_booking" else "consult",
                                       "found_on": purl, "how": "form", "context": info.get("link_text", "")[:80]})
    out["channels"] = list(channels.values())
    if out["channels"] and all(c["found_on"] != final and LANG_PATH.search(urllib.parse.urlparse(c["found_on"]).path)
                               for c in out["channels"]):
        out["flags"].append("foreign_only")
    return out


# ---------------- 모으기 ----------------

def load_entries() -> dict[str, dict]:
    return load_json(contacts_file()).get("entries", {}) if contacts_file().exists() else {}


def _registry_channels(reg: dict) -> list[dict]:
    """등록 목록의 Website and SNS Url 에 앱 대화·SNS 주소가 있으면 그것도 그 병원 공식 채널이다."""
    out = []
    for u in reg.get("websites", []):
        if c := classify(u):
            out.append({"type": c[0], "url": c[1], "role": _role(c[0], ""), "found_on": REGISTRY, "how": "registry", "context": ""})
    return out


def website_for(entry: dict) -> str:
    """수집할 홈페이지: 등록 목록 주소 중 앱 대화 주소가 아닌 것(일반 사이트 먼저), 없으면 매칭 확실한 심평원 주소,
    그것도 없으면 네이버 지역 검색이 같은 이름·주소로 준 홈페이지 (naver_sites)."""
    sites = [u for u in entry["registry"].get("websites", []) if not (classify(u) and classify(u)[0] != "instagram")]
    sites.sort(key=lambda u: host_of(u) in ACCOUNT_HOSTS)
    if sites:
        return sites[0]
    hira = entry.get("hira") or {}
    if entry["match"]["status"] != "certain":
        return ""
    if hira.get("url"):
        return clinics.website(hira)
    nv = (entry.get("naver") or {}).get("url", "")
    return "" if classify(nv) else nv   # 네이버에 올린 링크가 카카오·인스타 등이면 채널로 쓴다 (_naver_channels)


def _naver_channels(entry: dict) -> list[dict]:
    """네이버 지역 검색이 준 업체 링크가 앱 대화·SNS 주소면 그 병원이 네이버에 직접 올린 공식 채널이다 (2026-12-18)."""
    if c := classify((entry.get("naver") or {}).get("url", "")):
        return [{"type": c[0], "url": c[1], "role": _role(c[0], ""), "found_on": "naver_local", "how": "naver", "context": ""}]
    return []


def _has_app(channels: list[dict]) -> bool:
    return any(c["role"] in ("booking", "consult") for c in channels)


# ---------------- 네이버 지역 검색으로 홈페이지 찾기 (2026-12-08) ----------------
# 등록 목록·심평원에 홈페이지가 없는 기관 대부분이 네이버 지도에는 홈페이지를 올려 두었다 (운영자·표본 확인).
# 공식 검색 API(지역)만 쓴다 — 지도 화면 수집은 약관 위반. 주소는 단서일 뿐, 채널은 그 사이트에서 기존 규칙대로 모으고
# 이렇게 찾은 사이트는 naver_site 층으로 따로 검증한다.

NAVER_LOCAL = "https://naverapihub.apigw.ntruss.com/search/v1/local"   # NAVER API HUB 지역 검색 (검색어 트렌드와 같은 앱 인증 정보)
NAME_TAIL = re.compile(r"(의원|병원|클리닉|clinic)$", re.I)
NAVER_PLACE_HOSTS = ("map.naver.com", "place.naver.com", "naver.me")   # link 가 홈페이지가 아니라 네이버 장소 화면인 경우


def naver_configured() -> bool:
    return bool(os.environ.get("NAVER_CLIENT_ID") and os.environ.get("NAVER_CLIENT_SECRET"))


def _naver_local(query: str) -> list[dict]:
    req = urllib.request.Request(NAVER_LOCAL + "?" + urllib.parse.urlencode({"query": query, "display": 5}), headers={
        "X-NCP-APIGW-API-KEY-ID": os.environ["NAVER_CLIENT_ID"], "X-NCP-APIGW-API-KEY": os.environ["NAVER_CLIENT_SECRET"]})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode()).get("items", [])


_naver_search = _naver_local   # 테스트가 바꿔 끼운다


def _bare_name(name: str) -> str:
    return NAME_TAIL.sub("", re.sub(r"\s|\(.*?\)", "", name)).lower()


def naver_site(hira: dict) -> str:
    """네이버 지역 검색 결과 중 이름(의원·병원 뗀 앞부분이 한쪽을 품음)과 도로명 주소(도로·건물번호)가 둘 다 맞는 업체가
    올린 링크 — 홈페이지, 없으면 카카오·인스타그램·LINE 같은 채널 주소."""
    key = address_key_ko(hira.get("addr", ""), hira.get("sido", ""))
    name = _bare_name(hira.get("name", ""))
    if not key or len(name) < 2:
        return ""
    links = []
    for it in _naver_search(" ".join([hira["name"], *hira.get("district", "").split()[:1]])):
        title = _bare_name(re.sub(r"<[^>]+>", "", html.unescape(it.get("title", ""))))
        link = (it.get("link") or "").strip()
        if (len(title) >= 2 and (title.startswith(name) or name.startswith(title))
                and address_key_ko(it.get("roadAddress", ""), hira.get("sido", "")) == key
                and link.startswith(("http://", "https://")) and not host_of(link).endswith(NAVER_PLACE_HOSTS)):
            links.append(link)
    return next((u for u in links if not classify(u)), links[0] if links else "")   # 홈페이지 먼저, 없으면 카카오·인스타 등


def naver_sites(limit: int | None = None) -> dict:
    """매칭 확실 기관 중 홈페이지를 모르거나, 아는 사이트에서 예약·상담 채널을 못 찾은 곳만 네이버 지역 검색 (30일에 한 번).
    새로 찾으면 checked_at 을 지워 다음 collect 가 읽게 한다."""
    if not naver_configured():
        raise ContactError("NAVER_CLIENT_ID·NAVER_CLIENT_SECRET 이 없습니다 (NAVER API HUB 애플리케이션 — 지역 검색 선택)")
    entries = load_entries()
    now = datetime.now(timezone.utc)
    todo = [no for no, e in entries.items()
            if e["match"]["status"] == "certain" and e.get("hira") and not SKIP_TYPES.search(e["registry"]["type"])
            and (not website_for({**e, "naver": None}) or not _has_app((e.get("site") or {}).get("channels", [])))
            and _stale(e.get("naver") or {}, now)]
    done = Counter()
    for n, no in enumerate(todo[:limit] if limit else todo, 1):
        e = entries[no]
        url = naver_site(e["hira"])
        if url and url != (e.get("naver") or {}).get("url"):
            e.pop("checked_at", None)   # 새 홈페이지 — 다음 collect 가 읽는다
        e["naver"] = {"url": url, "checked_at": now_iso()}
        done["found" if url else "none"] += 1
        _sleep(0.1)   # 검색 API 초당 10건 한도 아래
        if n % 50 == 0:
            save_entries(entries)
    save_entries(entries)
    return dict(done)


def rebuild(registry: dict | None = None, hira: dict | None = None, ko: dict | None = None) -> dict[str, dict]:
    """등록 목록 + 심평원 매칭으로 기관 목록을 다시 만든다 (모은 채널은 그대로 둔다). 등록 목록에서 빠진 기관은 내린다."""
    registry = registry or load_json(registry_file())
    hira = hira if hira is not None else load_json(hira_file()).get("rows", {})
    ko = ko if ko is not None else (load_json(ko_registry_file()) if ko_registry_file().exists() else {})
    old = load_entries()
    idx = hira_index(hira, ko)
    entries = {}
    for r in registry["hospitals"]:
        m = match(r, idx)
        h = hira.get(m.get("hira", "")) if m["status"] in ("certain", "weak") else None
        entries[r["no"]] = {**old.get(r["no"], {}), "registry": r, "match": m, "hira": {**h, "id": m["hira"]} if h else None}
    save_entries(entries, registry)
    return entries


def save_entries(entries: dict, registry: dict | None = None) -> None:
    registry = registry or (load_json(registry_file()) if registry_file().exists() else {})
    save_json(contacts_file(), {"built_at": now_iso(), "registry_as_of": registry.get("as_of", ""),
                                "registry_fetched_at": registry.get("fetched_at", ""), "entries": entries})


def _stale(entry: dict, now: datetime) -> bool:
    checked = entry.get("checked_at")
    return not checked or (now - datetime.fromisoformat(checked)).days >= RECHECK_DAYS


def collect(limit: int | None = None, force: bool = False, workers: int = WORKERS) -> dict:
    """공식 사이트에서 채널 모으기. 피부과·성형외과(매칭 확실) 먼저, 그다음 다른 과 등록 기관(미용 근거 찾기).
    20곳마다 저장하므로 끊겨도 다음 실행이 이어서 한다. 연결이 안 된 곳(사이트 닫힘)은 다음 실행에서 다시 본다.
    연결 실패가 NET_DOWN 번 연달아 나면 우리 회선 문제로 보고 멈춘다."""
    if not (registry_file().exists() and hira_file().exists()):
        raise ContactError("등록 목록·심평원 자료가 없습니다 — 먼저 python -m pipeline.clinic_contacts refresh")
    entries = rebuild()
    now = datetime.now(timezone.utc)
    targets = [no for no, e in entries.items() if not SKIP_TYPES.search(e["registry"]["type"]) and (force or _stale(e, now))]
    targets.sort(key=lambda no: (not (entries[no]["match"]["status"] == "certain"), no))
    todo = targets[:limit] if limit else targets
    terms = site_terms()
    done = Counter()

    def work(no: str) -> dict:
        url = website_for(entries[no])
        site = collect_site(url, terms) if url else {"url": "", "status": "no_site", "flags": [], "channels": [], "procedures": {}, "pages": []}
        nv = (entries[no].get("naver") or {}).get("url", "")
        if nv and not classify(nv) and site_key(nv) != site_key(site.get("final_url") or url) and not _has_app(site["channels"]):
            extra = collect_site(nv, terms)   # 공공데이터의 옛 주소 대신 네이버에 올린 새 홈페이지에 채널이 있는 곳
            if extra["status"] == "ok":
                seen = {c["url"] for c in site["channels"]}
                site["channels"] += [{**c, "via": "naver"} for c in extra["channels"] if c["url"] not in seen]
                site["procedures"] = {**extra["procedures"], **site["procedures"]}
                site["naver_url"] = nv
        return site

    net_fail = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(work, no): no for no in todo}
        for n, fut in enumerate(as_completed(futures), 1):
            no = futures[fut]
            try:
                site = fut.result()
            except Exception as err:  # noqa: BLE001 — 한 곳의 오류로 전체를 멈추지 않는다 (다음 실행에서 다시)
                log.warning("채널 수집 실패 %s: %s", no, err)
                done["error"] += 1
                continue
            net_fail = net_fail + 1 if site.get("http") == 0 else 0
            if net_fail >= NET_DOWN:
                for f in futures:
                    f.cancel()
                save_entries(entries)
                raise ContactError(f"연결 실패가 {NET_DOWN}번 연달아 났습니다 — 회선을 확인하고 다시 실행하면 이어서 모읍니다 "
                                   f"(이번 실행: {dict(done)})")
            e = entries[no]
            own = _registry_channels(e["registry"]) + _naver_channels(e)
            site["channels"] = own + [c for c in site["channels"] if c["url"] not in {x["url"] for x in own}]
            e["site"] = site
            if site["status"] != "site_down":
                e["checked_at"] = now_iso()   # 닫힌 곳은 checked_at 없이 두어 다음 실행에서 다시 본다
            done[site["status"]] += 1
            if n % 20 == 0:
                save_entries(entries)
                log.info("채널 수집 %d/%d %s", n, len(todo), dict(done))
    save_entries(entries)
    return dict(done)


# ---------------- 판정 (표시 여부·층) ----------------

GENERIC_WORDS = {"the", "seoul", "korea", "korean", "clinic", "clinics", "plastic", "surgery", "dermatology", "derma", "skin",
                 "medical", "hospital", "center", "centre", "beauty", "aesthetic", "aesthetics", "gangnam", "global", "dr", "doctor",
                 "doctors", "plus", "international", "women", "womens", "mens", "co", "ltd", "inc"}


def _brand(entry: dict) -> tuple[str, str]:
    words = [w for w in re.findall(r"[a-z]+", entry["registry"].get("name_en", "").lower()) if w not in GENERIC_WORDS and len(w) >= 3]
    return site_key(website_for(entry)), words[0] if words else ""


def _same_brand(a: dict, b: dict) -> bool:
    (sa, wa), (sb, wb) = _brand(a), _brand(b)
    return bool((sa and sa == sb) or (wa and wa == wb))


def _hira_id(e: dict) -> str | None:
    return (e.get("hira") or {}).get("id") if e["match"]["status"] == "certain" else None


def annotate(entries: dict[str, dict], hashes: set[str] | None = None) -> dict[str, dict]:
    """기관마다 포함 근거·표시 채널·플래그·층 (저장하지 않고 매번 계산)."""
    if hashes is None:
        hashes = set(load_json(registry_file()).get("facilitators", [])) if registry_file().exists() else set()
    users: dict[str, set] = defaultdict(set)
    for no, e in entries.items():
        for c in (e.get("site") or {}).get("channels", []):
            users["u:" + c["url"]].add(no)
        if p := norm_phone(e["registry"].get("tel", "")):
            users["p:" + p].add(no)
    return {no: derive(no, e, users, hashes, entries) for no, e in entries.items()}


def derive(no: str, e: dict, users: dict[str, set], hashes: set[str], entries: dict[str, dict]) -> dict:
    reg, site, m = e["registry"], e.get("site"), e["match"]
    flags = set((site or {}).get("flags", []))
    if site and site.get("status") in ("site_down", "no_site", "robots"):
        flags.add(site["status"])
    if m["status"] in ("weak", "multiple"):
        flags.add("match_weak")
    if "ko_registry" in m.get("signals", []):
        flags.add("match_ko")
    elif "name" in m.get("signals", []):
        flags.add("match_name")
    if site and site.get("url") and site["url"] == (e.get("naver") or {}).get("url"):
        flags.add("naver_site")
    subjects = sorted((e.get("hira") or {}).get("subjects", [])) if m["status"] == "certain" else []
    procedures = (site or {}).get("procedures", {})
    basis = [SUBJECTS[s] for s in subjects] or (["aesthetic"] if len(procedures) >= 2 else [])
    if not subjects and len(procedures) == 1:
        flags.add("aesthetic_weak")
    if SKIP_TYPES.search(reg.get("type", "")) or not site:   # 수집 전에는 표시하지 않는다
        basis = []

    def shared(key: str) -> bool:
        others = users.get(key, set()) - {no}
        if others:
            flags.add("shared_number")
            if all(_same_brand(e, entries[o]) for o in others):
                flags.add("chain")
        return bool(others)

    me = (e.get("hira") or {}).get("id") if m["status"] == "certain" else None
    found = (site or {}).get("channels", [])
    many = {t for t in ("naver_booking", "kakao") if len({c["url"] for c in found if c["type"] == t and c.get("how") not in OWNER_LISTED}) > 1}
    channels = []
    for c in found:
        if c["type"] in many:
            continue
        if "blog_only" in flags and c["role"] == "sns" and c.get("how") not in OWNER_LISTED:
            continue  # 유튜브·블로그가 홈페이지인 곳의 인스타는 원장 개인 계정인 경우가 있었다 (2026-12-08 표본) — 앱 채널만 쓴다
        if c["type"] in ("site_booking", "site_form") and NOT_CONTACT.search(
                urllib.parse.unquote(urllib.parse.urlparse(c["url"]).path) + " " + c.get("context", "")):
            continue  # 예전 수집분에도 같은 제외 규칙 (칼럼·가맹 문의 등)  # 지점이 여럿인 사이트 — 네이버 예약·카카오가 여러 개면 어느 것이 이 지점 것인지 모른다
        if c["type"] == "whatsapp" and _h("p:" + norm_phone(c["url"].rsplit("/", 1)[-1])) in hashes:
            flags.add("facilitator")
            continue
        if shared("u:" + c["url"]) and (c["role"] == "booking" or c["type"] in ("site_booking", "site_form")) and any(
                not me or _hira_id(entries[o]) != me for o in users["u:" + c["url"]] - {no}):
            continue  # 다른 기관(다른 지점)과 같은 예약 링크·사이트 양식 — 어느 지점 것인지 모른다
        ctx = c.get("context", "")
        if c["role"] == "booking" and c["type"] in MESSENGERS and NAVER_ONLY.search(ctx) and not MESSENGER_WORDS.search(ctx):
            c = {**c, "role": "consult"}  # 예전 수집분도 같은 규칙으로
        channels.append(c)
    app = [c for c in channels if c["role"] in ("booking", "consult")]
    sns = [c for c in channels if c["role"] == "sns"]
    shown = app or sns
    if not shown:
        phone = norm_phone(reg.get("tel", ""))
        if phone and _h("p:" + phone) in hashes:
            flags.add("facilitator")
        elif phone.startswith("01"):
            flags.add("mobile_number")
        elif (link := phone_link(reg.get("tel", ""))) and not shared("p:" + phone) and phone_in_region(
                phone, (e.get("hira") or {}).get("sido", "")):
            shown.append({"type": "tel", "url": link[0], "label": link[1], "role": "phone", "found_on": REGISTRY, "how": "registry"})
        elif m["status"] == "certain" and (link := phone_link((e.get("hira") or {}).get("tel", ""))):
            shown.append({"type": "tel", "url": link[0], "label": link[1], "role": "phone", "found_on": "HIRA", "how": "hira"})
        email = reg.get("email", "").strip()
        if email and _h("e:" + email.lower()) in hashes:
            flags.add("facilitator")
        elif re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", email):
            shown.append({"type": "email", "url": f"mailto:{email}", "label": "email", "role": "phone", "found_on": REGISTRY, "how": "registry"})
    seen: set[str] = set()
    shown = [c for c in sorted(shown, key=lambda c: (ROLE_ORDER[c["role"]], TYPE_ORDER.index(c["type"])))
             if not (c["type"] in seen or seen.add(c["type"]))]
    if any(c.get("how") == "naver" or c.get("via") == "naver" for c in shown):
        flags.add("naver_channel")
    blocked = "shared_number" in flags and "chain" not in flags
    d = {"basis": basis, "flags": sorted(flags), "channels": shown, "blocked": blocked, "included": bool(basis)}
    d["stratum"] = stratum(d)
    return d


def stratum(d: dict) -> str | None:
    """검증 층 — 위험하고 드문 층부터 (한 기관은 처음 걸리는 층 하나에만). 표시하지 않는 층(match_weak·aesthetic_weak)은
    누락·오매칭 비율을 재려고 본다."""
    flags = set(d["flags"])
    if not d["included"]:
        if "match_weak" in flags:
            return "match_weak"
        return "aesthetic_weak" if "aesthetic_weak" in flags else None
    roles = {c["role"] for c in d["channels"]}
    if "naver_channel" in flags:
        return "naver_channel"  # 네이버에 올린 채널·새 홈페이지에서 찾은 채널 — 새 출처라 다른 층보다 먼저 따로 검증 (2026-12-18)
    if "match_ko" in flags:
        return "match_ko"   # 한글 명단 이름으로 정한 매칭 — 채널 종류와 상관없이 매칭부터 따로 검증
    if "match_name" in flags:
        return "match_name"  # 주소 하나 + 이름 소리로 정한 매칭 — 같은 건물 다른 병원일 수 있어 따로 검증
    if "naver_site" in flags:
        return "naver_site"  # 네이버 지역 검색이 준 홈페이지 — 그 병원 사이트가 맞는지부터 따로 검증
    if flags & {"shared_number", "chain"}:
        return "shared"
    if flags & {"redirect_offsite", "foreign_only", "blog_only"}:
        return "ambiguous_site"
    if d["basis"] == ["aesthetic"]:
        return "aesthetic"
    if roles == {"sns"}:
        return "sns_only"
    if flags & {"site_down", "no_site", "robots"}:
        return "site_down"
    if not roles or roles == {"phone"}:
        return "phone_only"
    if any(c["role"] == "booking" and c["type"] in MESSENGERS for c in d["channels"]):
        return "booking_messenger"
    return "booking_page" if "booking" in roles else "consult_only"


CHECKS = {  # 층마다 사람이 확인할 것 (기획서 6장)
    "shared": "같은 채널을 쓰는 다른 등록 기관이 같은 브랜드 체인인가 (대행업체 아님)",
    "match_weak": "매칭 후보가 그 등록 기관이 맞는가 (표시하지 않는 층 — 매칭 규칙 점검용)",
    "match_ko": "한글 등록 명단 이름으로 고른 심평원 기관(한글 이름)이 그 영문 등록 기관과 같은 곳인가 (사이트·주소·전화) + 채널이 그 병원 것인가",
    "match_name": "근거 하나(주소·전화)뿐인 매칭을 영문·한글 이름이 같은 소리라서 확실로 본 곳 — 같은 건물의 다른 병원이 아닌가 (사이트 상호·주소) + 채널이 그 병원 것인가",
    "naver_site": "네이버 지역 검색으로 찾은 홈페이지가 그 병원(이름·주소·전화) 공식 사이트이고 채널이 그 병원 것인가",
    "naver_channel": "네이버 지역 검색이 준 카카오·인스타·LINE 주소, 또는 네이버에 올린 다른 홈페이지에서 찾은 채널이 그 병원 것인가",
    "ambiguous_site": "넘어간 사이트·외국어 페이지·블로그가 그 병원 공식 채널인가",
    "aesthetic": "그 기관이 실제로 미용 시술을 하는가 (근거 용어가 자기 진료 안내에 있나)",
    "aesthetic_weak": "실제 미용 기관인데 빠졌는가 (누락률 추정)",
    "sns_only": "인스타그램·위챗이 병원 공식 계정인가 (대행·개인 계정 아님)",
    "site_down": "사이트가 정말 없거나 닫혔나 (일시 오류 아님) · robots.txt 로 막힌 곳은 등록 전화·이메일이 지금도 맞나",
    "phone_only": "사이트에 실제로 앱 채널이 없었나 (누락) · 등록 전화·이메일이 지금도 맞나",
    "booking_messenger": "그 앱 대화로 실제 예약을 받는가 (상담만이면 오분류)",
    "booking_page": "예약 페이지가 그 병원 것이고 열리는가",
    "consult_only": "상담 채널이 그 병원 것이고 열리는가",
}


# ---------------- 층화 표본·검증 ----------------

def wilson_upper(errors: int, n: int, z: float = 1.96) -> float:
    if not n:
        return 1.0
    p = errors / n
    return (p + z * z / (2 * n) + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def sample(seed: int | None = None, per: int = SAMPLE_PER, census: int = CENSUS_MAX, today: date | None = None,
           strata: set[str] | None = None) -> Path:
    """층마다 무작위 표본 (20곳 이하 층은 전수). 시드를 같이 적어 다시 뽑을 수 있게 한다. 같은 표본은 다시 쓰지 않는다.
    strata: 이 층만 뽑는다 (새로 생긴 층만 검증 — 다른 층은 이전 결과를 그대로 쓴다)."""
    entries = load_entries()
    if not entries:
        raise ContactError("모은 자료가 없습니다 — refresh·collect 먼저")
    derived = annotate(entries)
    seed = seed if seed is not None else random.SystemRandom().randrange(10**6)
    rng = random.Random(seed)
    groups: dict[str, list[str]] = defaultdict(list)
    for no, d in derived.items():
        if d["stratum"]:
            groups[d["stratum"]].append(no)
    items = {}
    for s in sorted(groups):
        if strata and s not in strata:
            continue
        members = sorted(groups[s])
        for no in sorted(members if len(members) <= census else rng.sample(members, min(per, len(members)))):
            e, d = entries[no], derived[no]
            items[no] = {"stratum": s, "census": len(members) <= census, "result": None, "note": "",
                         "snapshot": {"name_en": e["registry"]["name_en"], "region": e["registry"].get("region", ""),
                                      "website": website_for(e), "match": e["match"],
                                      "hira_name": (e.get("hira") or {}).get("name", ""), "basis": d["basis"],
                                      "flags": d["flags"], "procedures": (e.get("site") or {}).get("procedures", {}),
                                      "channels": [{k: c.get(k) for k in ("type", "role", "url", "found_on", "how")} for c in d["channels"]]}}
    today = today or date.today()
    path = verify_dir() / f"{today.isoformat()}.json"
    n = 2
    while path.exists():
        path = verify_dir() / f"{today.isoformat()}-{n}.json"
        n += 1
    save_json(path, {"seed": seed, "created_at": now_iso(), "per": per, "census_max": census,
                     "sizes": {s: len(v) for s, v in groups.items()}, "items": items})
    return path


def verify_files() -> list[Path]:
    return sorted(verify_dir().glob("*.json"), key=lambda p: (p.stem[:10], int(p.stem[11:] or 1))) if verify_dir().exists() else []


def verify_state() -> dict:
    """층별 최신 완료 결과 + 틀렸다고 확인된 기관(그때 본 채널 그대로면 숨김)."""
    strata: dict[str, dict] = {}
    bad: dict[str, list[str]] = {}
    for path in verify_files():
        data = load_json(path)
        by: dict[str, list[dict]] = defaultdict(list)
        for no, it in data["items"].items():
            by[it["stratum"]].append(it)
            if it["result"] == "bad":
                bad[no] = [c["url"] for c in it["snapshot"]["channels"]]
            elif it["result"] == "ok":
                bad.pop(no, None)
        for s, its in by.items():
            if any(it["result"] is None for it in its):
                continue  # 다 보기 전에는 이전 결과를 그대로 쓴다
            k, n, census = sum(it["result"] == "bad" for it in its), len(its), all(it["census"] for it in its)
            upper = wilson_upper(k, n)
            strata[s] = {"file": path.name, "n": n, "errors": k, "census": census, "upper": round(upper, 3),
                         "pass": k == 0 or census or upper <= MAX_ERROR}
    return {"strata": strata, "bad": bad}


def mark(ref: str, result: str, note: str = "") -> str:
    if result not in ("ok", "bad"):
        raise ContactError("결과는 ok 또는 bad")
    files = verify_files()
    if not files:
        raise ContactError("표본이 없습니다 — python -m pipeline.clinic_contacts sample")
    data = load_json(files[-1])
    keys = list(data["items"])
    no = keys[int(ref) - 1] if ref.isdigit() and 0 < int(ref) <= len(keys) else ref
    if no not in data["items"]:
        raise ContactError(f"표본에 없는 번호: {ref}")
    data["items"][no].update(result=result, note=note, checked_at=now_iso())
    save_json(files[-1], data)
    left = sum(it["result"] is None for it in data["items"].values())
    return f"{no} {result} — 남은 확인 {left}곳"


def verify_list(stratum_name: str | None = None) -> str:
    files = verify_files()
    if not files:
        return "표본이 없습니다 — python -m pipeline.clinic_contacts sample"
    data = load_json(files[-1])
    lines = [f"{files[-1].name} (시드 {data['seed']}) — 확인 안 한 곳"]
    for i, (no, it) in enumerate(data["items"].items(), 1):
        if it["result"] is not None or (stratum_name and it["stratum"] != stratum_name):
            continue
        s = it["snapshot"]
        match_note = f"{s['match']['status']} {'+'.join(s['match'].get('signals', []))} → {s['hira_name'] or '-'}"
        lines += [f"\n{i}. [{it['stratum']}] {s['name_en']} ({s['region']}) {no}",
                  f"   사이트: {s['website'] or '-'} · 매칭: {match_note} · 근거: {', '.join(s['basis']) or '-'}",
                  f"   플래그: {', '.join(s['flags']) or '-'} · 시술 용어: {', '.join(v['term'] for v in s['procedures'].values()) or '-'}"]
        lines += [f"   - {c['type']} ({c['role']}) {c['url']} ← {c['found_on']}" for c in s["channels"]] or ["   - 채널 없음"]
        lines.append(f"   확인: {CHECKS.get(it['stratum'], '')}")
    return "\n".join(lines)


# ---------------- 사이트용 ----------------

_cache: dict = {}


def _visible(no: str, d: dict, state: dict) -> bool:
    s = state["strata"].get(d["stratum"] or "")
    bad = state["bad"].get(no)
    return (d["included"] and not d["blocked"] and bool(s and s["pass"])
            and not (bad is not None and bad == [c["url"] for c in d["channels"]]))


def _without_naver(e: dict) -> dict:
    site = e.get("site") or {}
    keep = [c for c in site.get("channels", []) if c.get("how") != "naver" and c.get("via") != "naver"]
    return {**e, "naver": None, "site": {**site, "channels": keep} if site else site}


def public() -> dict:
    """검증을 통과한 기관만: {"by_hira": {심평원 id: 기관}, "list": [기관 (영문 이름 A–Z)], "as_of": 기준}.
    파일이 바뀌지 않았으면 다시 계산하지 않는다 (빌드 한 번에 글마다 부른다)."""
    files = [contacts_file(), registry_file(), hira_file(), *verify_files()]
    stamp = tuple((str(f), f.stat().st_mtime) for f in files if f.exists())
    if _cache.get("stamp") == stamp:
        return _cache["data"]
    entries = load_entries()
    derived = annotate(entries) if entries else {}
    state = verify_state()
    held = {no for no, d in derived.items() if d["stratum"] == "naver_channel"}
    if held and not (state["strata"].get("naver_channel") or {}).get("pass"):
        # 네이버에서 찾은 채널은 검증 전 — 그 채널만 빼고 전에 보이던 대로 판정한다 (기관을 통째로 숨기지 않게)
        again = annotate({**entries, **{no: _without_naver(entries[no]) for no in held}})
        derived.update({no: again[no] for no in held})
    hira_data = load_json(hira_file()) if hira_file().exists() else {}
    counts = {k: r.get("doctors") for k, r in (hira_data.get("rows") or {}).items()}  # 의사 수는 최신 심평원 목록에서 (2026-12-23)
    out = []
    for no, d in derived.items():
        if not _visible(no, d, state):
            continue
        e = entries[no]
        reg, hira = e["registry"], (e.get("hira") or {}) if e["match"]["status"] == "certain" else {}
        out.append({"no": no, "name_en": reg["name_en"], "name_ko": hira.get("name", ""), "type": reg.get("type", ""),
                    "region": reg.get("region", ""), "district": district_en(reg.get("address", "")), "address": reg.get("address", ""),
                    "addr_ko": hira.get("addr", ""), "basis": d["basis"], "channels": d["channels"], "hira_id": hira.get("id", ""),
                    "website": website_for(e), "doctors": counts.get(hira.get("id", ""))})
    out.sort(key=lambda x: (x["name_en"].casefold(), x["no"]))
    data = {"list": out, "by_hira": {x["hira_id"]: x for x in out if x["hira_id"]},
            "eligible": sum(d["included"] for d in derived.values()),  # 기준에 맞는 기관 (검증 통과 전 층 포함)
            "as_of": (load_json(registry_file()).get("as_of", "") if registry_file().exists() else ""),
            "hira_as_of": (hira_data.get("fetched_at") or "")[:10]}
    _cache.update(stamp=stamp, data=data)
    return data


# ---------------- 명령 ----------------

def status_text() -> str:
    entries = load_entries()
    if not entries:
        return "모은 자료가 없습니다 — python -m pipeline.clinic_contacts refresh 후 collect"
    derived = annotate(entries)
    reg = load_json(registry_file()) if registry_file().exists() else {}
    matches = Counter(e["match"]["status"] for e in entries.values())
    signals = Counter("+".join(e["match"].get("signals", [])) for e in entries.values() if e["match"]["status"] == "certain")
    collected = [e for e in entries.values() if e.get("site")]
    sites = Counter(e["site"]["status"] for e in collected)
    basis = Counter("+".join(d["basis"]) for d in derived.values() if d["included"])
    strata = Counter(d["stratum"] for d in derived.values() if d["stratum"])
    state = verify_state()
    visible = sum(_visible(no, d, state) for no, d in derived.items())
    ko = load_json(ko_registry_file()) if ko_registry_file().exists() else {}
    lines = [f"등록 병원 {len(entries)}곳 (목록 기준 {reg.get('as_of', '?')}, 유치업자 {reg.get('facilitator_count', 0)}곳 비교용"
             + (f", 한글 명단 기준 {ko['as_of']} {ko['count']}곳)" if ko else ", 한글 명단 없음)"),
             "매칭: " + ", ".join(f"{k} {v}" for k, v in matches.most_common()) + " · 확실 근거: "
             + (", ".join(f"{k} {v}" for k, v in signals.most_common()) or "-"),
             f"수집: {len(collected)}곳 (" + (", ".join(f"{k} {v}" for k, v in sites.most_common()) or "-") + ")",
             "포함: " + (", ".join(f"{k} {v}" for k, v in basis.most_common()) or "-"),
             "검증 층 (크기 · 결과):"]
    for s, n in sorted(strata.items()):
        r = state["strata"].get(s)
        verdict = (f"{'통과' if r['pass'] else '숨김'} — {r['n']}곳 중 오류 {r['errors']}, 상한 {r['upper']:.0%}"
                   + (" (전수)" if r["census"] else "")) if r else "미검증"
        lines.append(f"- {s}: {n}곳 · {verdict}")
    lines.append(f"표시 가능: {visible}곳 (site.yaml clinic_contacts 를 켜야 사이트에 나온다)")
    return "\n".join(lines)


def schedule_file() -> Path:
    return data_dir() / "contacts_schedule.json"


def monthly_day(day: date) -> bool:
    """매월 둘째 월요일."""
    return day.weekday() == 0 and 8 <= day.day <= 14


def registry_head() -> tuple[str, int]:
    """등록 목록 첫 쪽만 — 목록 기준(Updated as of)과 마지막 쪽 번호 (2주 변동 점검용, 한 번 요청)."""
    page = _get_retry(REGISTRY)
    last = re.search(r'curPage=(\d+)" title="Last"', page)
    as_of = re.search(r"Updated as of\s*([^<]+?)\.?\s*<", page)
    return (as_of[1].strip() if as_of else ""), (int(last[1]) if last else 1)


def monthly_refresh() -> list[str]:
    data = refresh_registry()
    rows = refresh_hira()
    ko_line = _ko_refresh_line()
    rebuild(data, rows)
    found = naver_sites() if naver_configured() else {}
    done = collect()
    return [f"🏥 등록 기관 채널 월간 갱신 — 목록 기준 {data['as_of']} · 등록 병원 {len(data['hospitals'])}곳 · 심평원 {len(rows)}곳",
            ko_line, *(["네이버 홈페이지 찾기: " + ", ".join(f"{k} {v}" for k, v in found.items())] if found else []),
            "채널 수집: " + (", ".join(f"{k} {v}" for k, v in done.items()) or "새로 볼 곳 없음"),
            status_text().splitlines()[-1]]


def _check_summary(history: list[dict]) -> str:
    seen = [h for h in history if h.get("as_of")]
    changes = [h for a, h in zip(seen, seen[1:]) if h["as_of"] != a["as_of"]]
    found = (", ".join(f"{h['date']} {h['kind']} → {h['as_of']}" for h in changes) or "없음")
    return (f"🏥 등록 목록 2주 변동 점검 6개월 끝 ({len(seen)}번 확인) — 목록 기준이 바뀐 때: {found}. "
            "월간 갱신 사이(2주 점검)에서 바뀐 적이 없으면 점검을 빼도 된다 (clinic_contacts.CHECK_UNTIL)")


def scheduled(today: date | None = None, refresh=None, head=None) -> tuple[int, list[str]]:
    """크론이 매일 부른다. 둘째 월요일 = 월간 갱신(실패하면 다음 날부터 매일 다시, RETRY_DAYS 째도 실패하면 알림 후 다음 달로),
    그 밖의 월요일 = 마지막 확인에서 14일 지났으면 목록 기준만 확인(바뀌었을 때만 알림). 출력이 텔레그램으로 간다."""
    today = today or date.today()
    refresh, head = refresh or monthly_refresh, head or registry_head
    state = load_json(schedule_file()) if schedule_file().exists() else {}
    history = state.setdefault("history", [])
    month = today.strftime("%Y-%m")
    retry = state.get("retry")
    if retry or (monthly_day(today) and state.get("month") != month):
        try:
            lines = refresh()
        except Exception as e:  # noqa: BLE001 — 실패해도 지난 자료는 그대로, 다음 날 다시
            first = date.fromisoformat(retry["first"]) if retry else today
            log.warning("월간 갱신 실패 (%s 부터): %s", first, e)
            if (today - first).days < RETRY_DAYS:
                state["retry"] = {"first": first.isoformat(), "error": str(e)[:300]}
                save_json(schedule_file(), state)
                return 0, []
            state.pop("retry", None)
            state["month"] = first.strftime("%Y-%m")  # 이번 달은 포기 — 지난 자료로 표시, 다음 달 둘째 월요일에 다시
            save_json(schedule_file(), state)
            return 1, [f"⚠️ 등록 기관 채널 월간 갱신이 {first}부터 {RETRY_DAYS + 1}번 실패했습니다: {str(e)[:300]}",
                       "지난 자료로 계속 표시합니다. 원인을 고친 뒤: python -m pipeline.clinic_contacts refresh → collect"]
        reg = load_json(registry_file()) if registry_file().exists() else {}
        state.pop("retry", None)
        state["month"] = month
        history.append({"date": today.isoformat(), "kind": "refresh", "as_of": reg.get("as_of", "")})
        save_json(schedule_file(), state)
        return 0, lines
    if today.weekday() != 0:
        return 0, []
    last = max((date.fromisoformat(h["date"]) for h in history), default=None)
    if today > CHECK_UNTIL:
        if state.get("check_summary"):
            return 0, []
        state["check_summary"] = today.isoformat()
        save_json(schedule_file(), state)
        return 0, [_check_summary(history)]
    if last and (today - last).days < CHECK_EVERY_DAYS:
        return 0, []
    try:
        as_of, pages = head()
    except Exception as e:  # noqa: BLE001 — 점검만이라 조용히, 다음 월요일에 다시
        log.warning("등록 목록 변동 점검 실패: %s", e)
        return 0, []
    before = next((h["as_of"] for h in reversed(history) if h.get("as_of")), None)
    if before is None and registry_file().exists():
        before = load_json(registry_file()).get("as_of")
    history.append({"date": today.isoformat(), "kind": "check", "as_of": as_of, "pages": pages})
    save_json(schedule_file(), state)
    if before is not None and as_of != before:
        return 0, [f"🏥 등록 병원 목록 기준이 바뀌었습니다: {before} → {as_of} (2주 점검, {pages}쪽) — 다음 월간 갱신(둘째 월요일)에 반영. "
                   "바로 하려면 python -m pipeline.clinic_contacts refresh"]
    return 0, []


def main(argv: list[str] | None = None) -> int:
    load_env_file()  # 터미널에서 직접 돌릴 때도 DATA_GO_KR_KEY (크론은 스크립트가 이미 넣어 준다)
    parser = argparse.ArgumentParser(description="등록 외국인환자 유치 의료기관의 예약·상담 채널")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("refresh", help="등록 병원·유치업자 목록 + 심평원 전국 피부과·성형외과")
    c = sub.add_parser("collect", help="공식 사이트에서 채널 모으기")
    c.add_argument("--limit", type=int)
    c.add_argument("--force", action="store_true")
    c.add_argument("--workers", type=int, default=WORKERS)
    sub.add_parser("status")
    sub.add_parser("scheduled", help="크론: 둘째 월요일 월간 갱신·실패 재시도·2주 변동 점검")
    s = sub.add_parser("sample", help="층화 무작위 표본")
    s.add_argument("--seed", type=int)
    s.add_argument("--stratum", nargs="+", help="이 층만 (예: match_ko)")
    nv = sub.add_parser("naver-sites", help="홈페이지 모르는 기관을 네이버 지역 검색으로 (그다음 collect)")
    nv.add_argument("--limit", type=int)
    sub.add_parser("ko-registry", help="한글 등록 명단만 받아 매칭 다시 (심평원·등록 목록은 지난 자료)")
    v = sub.add_parser("verify")
    v.add_argument("action", nargs="?", default="list", choices=["list", "mark"])
    v.add_argument("ref", nargs="?")
    v.add_argument("result", nargs="?")
    v.add_argument("note", nargs="*")
    v.add_argument("--stratum")
    args = parser.parse_args(argv)
    if args.cmd == "refresh":
        data = refresh_registry()
        rows = refresh_hira()
        ko_line = _ko_refresh_line()
        rebuild(data, rows)
        print(f"등록 병원 {len(data['hospitals'])}곳 ({data['as_of']}) · 유치업자 {data['facilitator_count']}곳 · 심평원 {len(rows)}곳")
        print(ko_line)
        print(status_text())
    elif args.cmd == "ko-registry":
        data = refresh_ko_registry()
        rebuild()
        print(f"한글 등록 명단: 기준 {data['as_of']} · {data['count']}곳")
        print(status_text())
    elif args.cmd == "naver-sites":
        print("네이버 홈페이지 찾기: " + (", ".join(f"{k} {v}" for k, v in naver_sites(args.limit).items()) or "볼 곳 없음"))
    elif args.cmd == "collect":
        done = collect(args.limit, args.force, args.workers)
        print("수집: " + (", ".join(f"{k} {v}" for k, v in done.items()) or "새로 볼 곳 없음"))
    elif args.cmd == "status":
        print(status_text())
    elif args.cmd == "scheduled":
        code, lines = scheduled()
        if lines:
            print("\n".join(lines))
        return code
    elif args.cmd == "sample":
        path = sample(args.seed, strata=set(args.stratum) if args.stratum else None)
        data = load_json(path)
        print(f"{path.name}: 표본 {len(data['items'])}곳 (시드 {data['seed']}) - python -m pipeline.clinic_contacts verify")
    elif args.action == "mark":
        if not (args.ref and args.result):
            parser.error("verify mark <번호> ok|bad [메모]")
        print(mark(args.ref, args.result, " ".join(args.note)))
    else:
        print(verify_list(args.stratum))
    return 0


if __name__ == "__main__":
    run_cli("clinic_contacts", main)
