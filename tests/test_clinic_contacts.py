"""등록 외국인환자 유치 기관의 공식 채널 (pipeline/clinic_contacts.py) — 목록 읽기·매칭·채널 찾기·표시 규칙·층화 검증.
병원 이름은 모두 가짜다."""

import json
import re

import pytest

from pipeline import clinic_contacts as cc
from pipeline import clinics, common


@pytest.fixture
def cdir(tmp_path, monkeypatch):
    monkeypatch.setenv("SKIN_CONTENT_DIR", str(tmp_path / "content"))
    monkeypatch.setattr(cc, "_sleep", lambda s: None)
    cc._cache.clear()
    yield tmp_path
    cc.set_fetcher()


def reg_item(no, name, area="Seoul", sites=(), addr="", tel="", email="", kind="Clinic"):
    site_block = ("<h5 class=\"h5\">Website and SNS Url</h5><ul class=\"text-wrap\"><!-- note -->"
                  + "".join(f'<li><a href="{u}" class="link-text">{u}</a></li>' for u in sites) + "</ul>") if sites else ""
    mail = f'<li><strong>E-Mail</strong> <a href="mailto:{email}">{email}</a></li>' if email else ""
    return (f'<li><div class="top"><span class="number">{no}</span><span class="title">{name}</span><span class="area">{area}</span>'
            f'<a href="javascript:void(0);"><span class="hd-element">open</span></a></div><div class="bottom"><div class="text-type01">'
            f'{site_block}<h5 class="h5">Address</h5><ul class="text-wrap"><li>{addr}<a href="https://www.google.com/maps?q=x" '
            f'class="btn btn-map">View on Map</a></li></ul><h5 class="h5">International Healthcare Center</h5><ul class="text-wrap info">'
            f'{mail}<!-- c --><li><strong>Tel</strong>{tel}</li><li><strong>Fax</strong>+82-02-000-0000</li></ul>'
            f'<h5 class="h5">Hospital Type</h5><ul class="text-wrap"><li>\n{kind}</li></ul></div></div></li>')


def reg_page(items, last=1):
    return (f'<html><ul class="accordion-list">{"".join(items)}</ul><p class="txt">Updated as of 10. 2026.</p>'
            f'<a rel="pageMove" href="?curPage={last}" title="Last" class="com last"></a></html>')


# ---- 등록 목록 읽기 ----

def test_registry_pages_parsed_and_guarded(cdir):
    pages = {cc.REGISTRY: reg_page([reg_item("M-1", "Alpha Skin Clinic", sites=["https://alpha.example"],
                                             addr="509, Gangnam-daero, Seocho-gu, Seoul, Korea", tel="+82-02-111-2222",
                                             email="intl@alpha.example")], last=2),
             cc.REGISTRY + "?curPage=2": reg_page([reg_item("M-2", "Beta Dental", kind="Dentistry Clinic", tel="+82-02-333-4444")], last=2),
             cc.FACILITATORS: reg_page([reg_item("A-1", "Gamma Agency", tel="+82-010-5555-6666", email="agent@mail.example")])}
    asked = []
    cc.set_fetcher(lambda url: asked.append(url) or (200, url, pages[url]))
    data = cc.refresh_registry()
    assert [h["no"] for h in data["hospitals"]] == ["M-1", "M-2"] and data["as_of"] == "10. 2026"
    alpha = data["hospitals"][0]
    assert alpha["websites"] == ["https://alpha.example"] and alpha["tel"] == "+82-02-111-2222" and alpha["email"] == "intl@alpha.example"
    assert alpha["address"] == "509, Gangnam-daero, Seocho-gu, Seoul, Korea" and alpha["type"] == "Clinic"
    assert cc.REGISTRY + "?curPage=2" in asked
    saved = json.dumps(common.load_json(cc.registry_file()), ensure_ascii=False)
    assert "Gamma Agency" not in saved and "5555" not in saved and "agent@" not in saved   # 유치업자는 비교용 해시만
    assert cc._h("p:" + cc.norm_phone("+82-010-5555-6666")) in data["facilitators"]
    # 목록이 갑자기 줄면 (페이지 구조 변경 의심) 갱신하지 않고 알린다 — 데이터는 그대로
    pages[cc.REGISTRY] = reg_page([], last=1)
    with pytest.raises(cc.ContactError, match="갱신하지 않았습니다"):
        cc.refresh_registry()
    assert len(common.load_json(cc.registry_file())["hospitals"]) == 2


def test_registry_read_failure_retries_then_stops(cdir):
    cc.set_fetcher(lambda url: (503, url, ""))
    with pytest.raises(cc.ContactError, match="읽지 못했습니다"):
        cc.crawl(cc.REGISTRY)


# ---- 영문 ↔ 한글 주소·전화 ----

@pytest.mark.parametrize("ko,en", [
    ("서울특별시 서초구 강남대로 509, 3층 (서초동)", "509, Gangnam-daero, Seocho-gu, Seoul, Korea"),
    ("서울특별시 강남구 논현로175길 6", "6, Nonhyeon-ro 175-gil, Gangnam-gu, Seoul, Korea"),
    ("서울특별시 강남구 선릉로 801, 2층", "2F, Seolleung-ro 801, Gangnam-gu, Seoul"),
    ("서울특별시 성동구 왕십리로 10", "10 Wangsimni-ro, Seongdong-gu, Seoul"),
    ("서울특별시 강남구 봉은사로 524", "524, Bongeunsa-ro, Gangnam-gu, Seoul"),
    ("경기도 성남시 분당구 판교역로 235", "235, Pangyoyeok-ro, Bundang-gu, Seongnam-si, Gyeonggi-do"),
    ("서울특별시 강남구 가로수길 5", "5, Garosu-gil, Gangnam-gu, Seoul"),
])
def test_road_address_keys_match_across_languages(ko, en):
    region = "Gyeonggi-do" if "Gyeonggi" in en else "Seoul"
    assert cc.address_key_ko(ko, ko[:2]) == cc.address_key_en(en, region) != ""


def test_address_without_building_number_or_road_gives_no_key():
    assert cc.address_key_en("Gangnam-daero, Seocho-gu, Seoul, Korea", "Seoul") == ""
    assert cc.address_key_en("7, 8F Finance Plaza", "Busan") == ""
    assert cc.address_key_ko("서울특별시 강남구 신사동 123-4", "서울") == ""


def test_phone_normalized_and_mobile_never_linked():
    assert cc.norm_phone("+82-02-6241-0001") == cc.norm_phone("02-6241-0001") == cc.norm_phone("+82-2-6241-0001") == "0262410001"
    assert cc.phone_link("+82-051-862-0102") == ("tel:+82518620102", "+82 51-862-0102")
    assert cc.phone_link("+82-010-1234-5678") is None          # 개인 휴대전화일 수 있다
    assert cc.norm_phone("1588-1234") == "15881234"


def test_phone_outside_its_region_is_not_shown():
    assert cc.phone_in_region("02-6951-5761", "서울") and cc.phone_in_region("051-862-0102", "부산")
    assert not cc.phone_in_region("031-248-7730", "서울")            # 2026-12-08: 강남 기관에 경기 번호가 적혀 있었다
    for raw in ("1588-1234", "070-4333-8276", "0507-1396-5012", "546-3491"):
        assert cc.phone_in_region(raw, "서울")                        # 지역번호가 없는 번호는 판단하지 않는다


# ---- 매칭 ----

def _hira(name, addr, tel="", url="", sido="서울", subjects=("14",)):
    return {"name": name, "addr": addr, "tel": tel, "url": url, "sido": sido, "subjects": list(subjects), "type": "의원"}


def test_match_needs_two_signals_for_certain():
    rows = {"a": _hira("알파피부과의원", "서울특별시 서초구 강남대로 509", "02-111-2222", "http://www.alpha.example"),
            "b": _hira("베타의원", "서울특별시 서초구 강남대로 509", "02-999-0000"),       # 같은 건물 다른 병원
            "c": _hira("감마피부과의원", "서울특별시 강남구 도산대로 111", "02-555-0000", "https://chain.example"),
            "d": _hira("감마피부과의원 2호점", "서울특별시 강남구 도산대로 222", "02-555-1111", "https://chain.example")}
    idx = cc.hira_index(rows)
    alpha = {"websites": ["https://alpha.example"], "tel": "+82-02-111-2222", "address": "509, Gangnam-daero, Seocho-gu, Seoul", "region": "Seoul"}
    assert cc.match(alpha, idx) == {"status": "certain", "hira": "a", "signals": ["address", "domain", "phone"]}
    only_building = {"websites": [], "tel": "", "address": "509, Gangnam-daero, Seocho-gu, Seoul", "region": "Seoul"}
    assert cc.match(only_building, idx)["status"] == "multiple"          # 같은 건물 두 곳 → 사람 확인
    branch = {"websites": ["https://chain.example/en"], "tel": "", "address": "222, Dosan-daero, Gangnam-gu, Seoul", "region": "Seoul"}
    assert cc.match(branch, idx) == {"status": "certain", "hira": "d", "signals": ["address", "domain"]}   # 체인 = 도메인 + 주소
    phone_only = {"websites": [], "tel": "+82-2-555-0000", "address": "", "region": "Seoul"}
    assert cc.match(phone_only, idx) == {"status": "weak", "hira": "c", "signals": ["phone"]}
    assert cc.match({"websites": [], "tel": "", "address": "", "region": "Seoul"}, idx) == {"status": "none"}


def test_korean_registry_name_resolves_uncertain_matches():
    rows = {"a": _hira("알파피부과의원", "서울특별시 서초구 강남대로 509", "02-111-2222"),
            "b": _hira("베타의원", "서울특별시 서초구 강남대로 509", "02-999-0000"),
            "c": _hira("감마피부과의원", "서울특별시 강남구 도산대로 111", "02-555-0000"),
            "d": _hira("델타 피부과의원", "광주광역시 동구 금남로 1", "062-111-0000", sido="전남광주"),
            "e": _hira("엡실론의원", "부산광역시 해운대구 해운대로 1", "051-111-0000", sido="부산"),
            "f": _hira("엡실론의원", "부산광역시 해운대구 해운대로 1", "051-222-0000", sido="부산")}
    ko = {"rows": [{"name": "베타의원", "region": "서울"}, {"name": "감마피부과의원", "region": "서울"},
                   {"name": "델타피부과의원", "region": "광주"}, {"name": "엡실론의원", "region": "부산"},
                   {"name": "알파피부과의원", "region": "부산"}]}                        # 같은 이름이라도 다른 시도
    idx = cc.hira_index(rows, ko)
    assert idx["registered"] == {"b", "c", "d", "e", "f"}                            # 띄어쓰기 무시, 광주 ⊂ 전남광주
    building = {"name_en": "Beta Clinic", "websites": [], "tel": "", "address": "509, Gangnam-daero, Seocho-gu, Seoul", "region": "Seoul"}
    assert cc.match(building, idx) == {"status": "certain", "hira": "b", "signals": ["address", "ko_registry", "name"]}
    other_in_building = {**building, "name_en": "Zeta Eye Center"}                   # 같은 건물의 다른 병원 (심평원 자료엔 없는 안과)
    assert cc.match(other_in_building, idx)["status"] == "multiple"                  # 주소+명단만으로는 정하지 않는다
    phone_only = {"websites": [], "tel": "+82-2-555-0000", "address": "", "region": "Seoul"}
    assert cc.match(phone_only, idx) == {"status": "certain", "hira": "c", "signals": ["ko_registry", "phone"]}
    two_named = {"name_en": "Epsilon Clinic", "websites": [], "tel": "", "address": "1, Haeundae-ro, Haeundae-gu, Busan", "region": "Busan"}
    assert cc.match(two_named, idx)["status"] == "multiple"                          # 이름이 같은 후보가 둘 → 그대로
    # 명단에 없어도 이름이 같은 소리인 후보가 하나면 주소 하나만으로 certain (2026-12-08 운영자 결정, match_name 층)
    assert cc.match(building, cc.hira_index(rows)) == {"status": "certain", "hira": "b", "signals": ["address", "name"]}
    assert cc.match(other_in_building, cc.hira_index(rows))["status"] == "multiple"


@pytest.mark.parametrize("en, ko, same", [
    ("Banana Plastic Surgery", "바나나성형외과의원", True),
    ("LaPrim Aesthetic Medical", "라프림의원", True),                                  # r/l, p/f 흔들림
    ("Liftora Plastic Surgery", "리프토라성형외과의원", True),
    ("Mellowin clinic Gangseo", "멜로윈의원 강서점", True),                            # 지점 이름은 빼고
    ("Corvan Central eye clinic", "미르나성형외과의원", False),                     # 같은 건물의 다른 병원
    ("Tessel clinic", "오브론성형외과의원", False),
    ("7 Harmony Dental Clinic", "누리온피부과의원", False),
])
def test_name_similarity_separates_same_and_other_clinics(en, ko, same):
    assert (cc.name_similarity(en, ko) >= cc.NAME_MIN) is same


@pytest.mark.parametrize("en, ko, ok", [
    ("Barun clinic", "바른의원", True),
    ("Rowan clinic", "리운의원", False),            # 자음 뼈대만 같다 (ln) — 모음까지 보면 다른 이름
    ("Suda Dental Clinic", "수다의원", False),      # 치과는 심평원 자료에 없다 → 같은 건물의 다른 병원
    ("Suda Dental Clinic", "수다치과의원", True),
])
def test_address_only_match_needs_sound_and_same_specialty(en, ko, ok):
    assert cc.name_similarity(en, ko) >= cc.NAME_MIN                                 # 뼈대는 넷 다 통과
    assert cc.name_only_certain(en, ko) is ok


def test_korean_registry_fetch_drops_personal_and_facilitator_rows(cdir, monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_KEY", "test-key")
    docs = {"paths": {"/3050000/v1/uddi:old": {"get": {"summary": "현황_20250722"}},
                      "/3050000/v1/uddi:new": {"get": {"summary": "현황_20260721"}}}}
    page = {"totalCount": 3, "data": [
        {"번호": 1, "기관구분": "의원", "상호명": " 알파피부과의원 ", "대표자명": "홍길동", "지역": "서울", "상태": "유지"},
        {"번호": 2, "기관구분": "유치사업자", "상호명": "베타트래블", "대표자명": "김철수", "지역": "서울", "상태": "유지"},
        {"번호": 3, "기관구분": "병원", "상호명": "감마병원", "대표자명": "이영희", "지역": "부산", "상태": "유지"}]}
    calls = []

    def get(url):
        calls.append(url)
        return docs if "oas/docs" in url else page
    data = cc.refresh_ko_registry(get)
    assert data["as_of"] == "20260721" and data["rows"] == [{"name": "알파피부과의원", "region": "서울"}, {"name": "감마병원", "region": "부산"}]
    assert "uddi:new" in calls[1]
    saved = cc.ko_registry_file().read_text(encoding="utf-8")
    assert "홍길동" not in saved and "베타트래블" not in saved and "test-key" not in saved
    calls.clear()
    cc.refresh_ko_registry(get)
    assert len(calls) == 1                                                            # 기준일이 같으면 목록만 보고 끝


# ---- 병원 사이트에서 채널 찾기 ----

HOME = """<html><head><title>Alpha Skin</title></head><body>
<nav><a href="/reservation/">온라인 예약</a> <a href="/en/">English</a> <a href="https://other-clinic.example/event">보톡스 이벤트</a></nav>
<a href="http://pf.kakao.com/_abcD/chat"><img src="k.png" alt="카카오톡 예약"></a>
<div class="quick" title="WhatsApp 상담" onclick="window.open('https://wa.me/821011112222')">WA</div>
<a href="https://m.booking.naver.com/booking/13/bizes/123456/items/1">네이버</a>
<a href="https://www.instagram.com/alpha_skin/">Instagram</a> <a href="https://www.instagram.com/p/XYZ/">post</a>
<img src="banner.jpg" alt="써마지 할인">
<p>리프팅 울쎄라 시술 안내 · 필러</p>
<script>var chat = "https://lin.ee/AbC123";</script>
</body></html>"""
RESERVE = """<html><head><title>예약</title></head><body><form><input type="text" name="n"><input type="tel" name="p">
<textarea name="m"></textarea></form></body></html>"""


def _site(pages, robots=""):
    def fetch(url):
        if url.endswith("/robots.txt"):
            return (200, url, robots) if robots else (404, url, "")
        return (200, url, pages[url]) if url in pages else (404, url, "")
    return fetch


def test_collect_site_finds_channels_roles_and_aesthetic_terms(cdir):
    cc.set_fetcher(_site({"https://alpha.example/": HOME, "https://alpha.example/reservation/": RESERVE,
                          "https://alpha.example/en/": "<html><body>English</body></html>"}))
    out = cc.collect_site("https://alpha.example/")
    by = {c["type"]: c for c in out["channels"]}
    assert by["kakao"]["url"] == "https://pf.kakao.com/_abcD" and by["kakao"]["role"] == "booking"   # 그림 설명 "예약"
    assert by["whatsapp"]["url"] == "https://wa.me/821011112222" and by["whatsapp"]["role"] == "consult"
    assert by["naver_booking"]["url"] == "https://booking.naver.com/booking/13/bizes/123456" and by["naver_booking"]["role"] == "booking"
    assert by["instagram"]["url"] == "https://www.instagram.com/alpha_skin/" and by["instagram"]["role"] == "sns"
    assert by["line"]["how"] == "script" and by["line"]["role"] == "consult"        # 스크립트 안 주소는 글자가 없어 상담으로
    assert by["site_booking"]["url"] == "https://alpha.example/reservation/" and by["site_booking"]["role"] == "booking"
    assert sum(c["type"] == "instagram" for c in out["channels"]) == 1             # 게시물 주소(/p/)는 계정 아님
    # 미용 근거: 본문·같은 사이트 링크 글자만 — 외부 링크(보톡스 이벤트)·배너 그림 설명(써마지)은 세지 않는다
    assert set(out["procedures"]) == {"ulthera", "filler"}
    assert out["status"] == "ok" and not out["flags"]


def test_only_real_booking_and_consult_pages_count_as_site_channels(cdir):
    """표본 검증(2026-11-30)에서 나온 오분류: 가맹 문의·모델 모집·오류 페이지는 입력 칸이 있어도 상담 채널이 아니다."""
    home = """<html><body><a href="/franchise/">가맹문의</a> <a href="/model">성형모델모집 상담</a>
    <a href="/bbs/write.php?bo_table=book">온라인예약</a> <a href="/counsel">온라인상담</a></body></html>"""
    cc.set_fetcher(_site({"https://beta.example/": home, "https://beta.example/franchise/": RESERVE,
                          "https://beta.example/model": RESERVE, "https://beta.example/counsel": RESERVE.replace("예약", "상담"),
                          "https://beta.example/bbs/write.php?bo_table=book": RESERVE.replace("예약", "오류안내 페이지")}))
    out = cc.collect_site("https://beta.example/")
    assert [(c["type"], c["url"]) for c in out["channels"]] == [("site_form", "https://beta.example/counsel")]


def test_own_kakao_redirect_page_is_followed(cdir):
    """표본 검증 3차: 카카오 버튼이 자기 사이트의 안내 페이지(링크·스크립트)를 거쳐 채널로 넘어가는 곳."""
    hop = '<script>location.replace("http://pf.kakao.com/_hop1/chat");</script>'
    cc.set_fetcher(_site({"https://g.example/": '<a href="/mobile/kakao.html?sid=1" target="kakao"><img src="k.jpg"></a>',
                          "https://g.example/mobile/kakao.html?sid=1": hop,
                          "https://h.example/": '<script>$(".k").click(function(){window.open("http://h.example/common/kakao.open.php")});</script>',
                          "http://h.example/common/kakao.open.php": hop.replace("_hop1", "_hop2")}))
    assert [c["url"] for c in cc.collect_site("https://g.example/")["channels"]] == ["https://pf.kakao.com/_hop1"]
    assert [c["url"] for c in cc.collect_site("https://h.example/")["channels"]] == ["https://pf.kakao.com/_hop2"]
    cc.set_fetcher(_site({"https://f.example/": '<frameset><frame src="https://f.example/xe/" name="top"><frame src=""></frameset>',
                          "https://f.example/xe/": '<a href="https://pf.kakao.com/_frm">카카오톡</a>'}))
    assert [c["url"] for c in cc.collect_site("https://f.example/")["channels"]] == ["https://pf.kakao.com/_frm"]   # 프레임셋 첫 화면
    sdk = "<script>Kakao.Channel.chat({ channelPublicId: '_sdk1' });</script>"
    cc.set_fetcher(_site({"https://r.example/": '<!-- <script>document.location="./old.php";</script> --><script>document.location="/main.php";</script>',
                          "https://r.example/main.php": sdk,
                          "https://m.example/": '<meta http-equiv="refresh" content="0;url=https://newsite.test">',
                          "https://newsite.test": "<script>Kakao.PlusFriend.createChatButton({ plusFriendId: '_sdk2' });</script>",
                          "https://t.example/": "<script>if(top!=self) top.location=this.location;</script>" + sdk}))
    assert [c["url"] for c in cc.collect_site("https://r.example/")["channels"]] == ["https://pf.kakao.com/_sdk1"]  # 스크립트로 넘기는 첫 화면
    moved = cc.collect_site("https://m.example/")
    assert [c["url"] for c in moved["channels"]] == ["https://pf.kakao.com/_sdk2"] and "redirect_offsite" in moved["flags"]
    assert [c["url"] for c in cc.collect_site("https://t.example/")["channels"]] == ["https://pf.kakao.com/_sdk1"]  # 따옴표 없는 대입은 넘기기 아님


def test_channel_url_fixes_from_sample_check():
    assert cc.classify("https://wa.me/8201081103469") == ("whatsapp", "https://wa.me/821081103469")   # +82 뒤 0
    assert cc.classify("https://plus.kakao.com/home/@%EC%9E%AC%EC%8B%9C%EC%95%84") == (
        "kakao", "https://plus.kakao.com/home/@%EC%9E%AC%EC%8B%9C%EC%95%84")


def test_second_sample_fixes():
    assert cc.host_of("http://www.피부과.com") == "피부과.com".encode("idna").decode()       # 넘어간 punycode 주소와 같은 사이트
    assert cc._role("kakao", "네이버 예약 감마피부과의원") == "consult"                        # 옆 글자가 네이버 예약
    assert cc._role("kakao", "카카오톡 예약") == "booking"
    page = '<script>var d = {"html":"<a href=\\"https:\\/\\/www.instagram.com\\/alpha_skin\\/\\">"};</script>'
    found = cc.analyze_page(page, "https://alpha.example", "alpha.example", {})["channels"]
    assert [(c["type"], c["url"]) for c in found] == [("instagram", "https://www.instagram.com/alpha_skin/")]


def test_booking_link_shared_with_another_institution_is_dropped():
    nb = ("naver_booking", "https://booking.naver.com/booking/13/bizes/9", "booking")
    kakao = ("kakao", "https://pf.kakao.com/_chain", "consult")
    entries = {"M-1": _entry("M-1", "Nova Clinic Busan", [nb, kakao], site="https://nova.example"),
               "M-2": _entry("M-2", "Nova Clinic Daegu", [nb, kakao], site="https://nova.example")}
    entries["M-3"] = _entry("M-3", "Nova Clinic Busan", [nb], site="https://nova.example")
    entries["M-3"]["hira"]["id"] = entries["M-1"]["hira"]["id"]                    # 같은 기관의 등록 두 건
    d = cc.annotate(entries, hashes=set())
    assert [c["type"] for c in d["M-1"]["channels"]] == ["kakao"]                    # 다른 지점과 같은 예약 링크는 뺀다
    assert [c["type"] for c in d["M-2"]["channels"]] == ["kakao"]                    # 체인 공통 상담 채널은 둔다
    old = _entry("M-9", "Rho", [("kakao", "https://pf.kakao.com/_rho", "booking")])
    old["site"]["channels"][0]["context"] = "네이버 예약"
    assert cc.annotate({"M-9": old}, hashes=set())["M-9"]["channels"][0]["role"] == "consult"   # 예전 수집분도


def test_korean_domain_is_requested_as_punycode(monkeypatch):
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        raise OSError("offline")
    monkeypatch.setattr(cc.urllib.request, "urlopen", urlopen)
    assert cc._http_get("http://www.한글병원.com/예약")[0] == 0
    assert seen == ["http://www.xn--bj0b04zmqhs7o.com/%EC%98%88%EC%95%BD"]


def test_robots_disallow_means_no_crawl(cdir):
    cc.set_fetcher(_site({"https://alpha.example/": HOME}, robots="User-agent: *\nDisallow: /"))
    out = cc.collect_site("https://alpha.example/")
    assert out["status"] == "robots" and out["channels"] == []


def test_redirect_to_other_domain_flagged(cdir):
    def fetch(url):
        if url.endswith("/robots.txt"):
            return 404, url, ""
        return 200, "https://elsewhere.example/home", "<html><a href='https://pf.kakao.com/_zz'>상담</a></html>"
    cc.set_fetcher(fetch)
    out = cc.collect_site("https://alpha.example/")
    assert "redirect_offsite" in out["flags"] and out["channels"][0]["type"] == "kakao"


# ---- 표시 규칙 ----

def _entry(no, name, channels=(), procedures=None, subjects=("14",), tel=None, email="", kind="Clinic",
           site="https://x.example", flags=(), status="ok"):
    certain = bool(subjects)
    digits = int(re.sub(r"\D", "", no) or 0)
    tel = tel if tel is not None else f"+82-02-700-{digits:04d}"   # 병원마다 다른 번호
    return {"registry": {"no": no, "name_en": name, "region": "Seoul", "websites": [site] if site else [], "tel": tel,
                         "email": email, "address": "1, Teheran-ro, Gangnam-gu, Seoul", "type": kind},
            "match": {"status": "certain", "hira": f"h{no}", "signals": ["domain", "phone"]} if certain else {"status": "none"},
            "hira": {"id": f"h{no}", "name": f"{name} 한글", "addr": "서울특별시 강남구 테헤란로 1", "tel": "02-123-4567",
                     "subjects": list(subjects)} if certain else None,
            "site": {"url": site, "status": status, "flags": list(flags), "procedures": procedures or {},
                     "channels": [{"type": t, "url": u, "role": r, "found_on": site, "how": "link"} for t, u, r in channels]},
            "checked_at": "2026-11-30T00:00:00+00:00"}


def test_display_order_fallbacks_and_exclusions():
    entries = {
        "M-1": _entry("M-1", "Alpha", [("instagram", "https://www.instagram.com/a/", "sns"), ("whatsapp", "https://wa.me/8210", "consult"),
                                       ("kakao", "https://pf.kakao.com/_a", "booking"), ("naver_booking", "https://booking.naver.com/booking/13/bizes/1", "booking")]),
        "M-2": _entry("M-2", "Beta", [("instagram", "https://www.instagram.com/b/", "sns")]),
        "M-3": _entry("M-3", "Gamma", tel="+82-02-111-2222", email="intl@gamma.example"),
        "M-4": _entry("M-4", "Delta", tel="+82-010-1234-5678"),
        "M-5": _entry("M-5", "Epsilon", [("whatsapp", "https://wa.me/821055556666", "consult")]),
        "M-6": _entry("M-6", "Zeta Teeth", kind="Dentistry Clinic"),
        "M-7": _entry("M-7", "Eta", subjects=(), procedures={"botox": {}, "filler": {}}),
        "M-8": _entry("M-8", "Theta", subjects=(), procedures={"botox": {}}),
    }
    d = cc.annotate(entries, hashes={cc._h("p:" + cc.norm_phone("821055556666"))})
    assert [c["type"] for c in d["M-1"]["channels"]] == ["naver_booking", "kakao", "whatsapp"]   # 예약 → 상담, SNS 는 앱이 없을 때만
    assert [c["type"] for c in d["M-2"]["channels"]] == ["instagram"] and d["M-2"]["stratum"] == "sns_only"
    assert [(c["type"], c["url"]) for c in d["M-3"]["channels"]] == [("tel", "tel:+8221112222"), ("email", "mailto:intl@gamma.example")]
    assert d["M-3"]["stratum"] == "phone_only"
    assert "mobile_number" in d["M-4"]["flags"] and all(c["type"] != "tel" for c in d["M-4"]["channels"])
    assert "facilitator" in d["M-5"]["flags"] and all(c["type"] != "whatsapp" for c in d["M-5"]["channels"])   # 유치업자 번호 제외
    assert not d["M-6"]["included"]                                                                       # 치과는 대상 아님
    assert d["M-7"]["basis"] == ["aesthetic"] and d["M-7"]["stratum"] == "aesthetic"
    assert not d["M-8"]["included"] and d["M-8"]["stratum"] == "aesthetic_weak"
    assert d["M-1"]["basis"] == ["dermatology"] and d["M-1"]["stratum"] == "booking_messenger"


def test_shared_channel_blocked_unless_same_brand():
    shared = [("kakao", "https://pf.kakao.com/_shared", "consult")]
    entries = {"M-1": _entry("M-1", "Lumen Skin Clinic", shared, site="https://lumen-a.example"),
               "M-2": _entry("M-2", "Orbit Plastic Surgery", shared, site="https://orbit.example"),
               "M-3": _entry("M-3", "Nova Clinic Gangnam", [("kakao", "https://pf.kakao.com/_nova", "consult")], site="https://nova.example"),
               "M-4": _entry("M-4", "Nova Clinic Busan", [("kakao", "https://pf.kakao.com/_nova", "consult")], site="https://nova.example/busan")}
    d = cc.annotate(entries, hashes=set())
    assert d["M-1"]["blocked"] and d["M-2"]["blocked"]                     # 다른 병원이 같은 채널 = 대행업체 의심 → 사람 확인
    assert not d["M-3"]["blocked"] and "chain" in d["M-3"]["flags"]         # 같은 브랜드 지점은 정상
    assert d["M-3"]["stratum"] == "shared"


def test_instagram_from_video_or_blog_homepage_is_not_shown():
    yt = "https://www.youtube.com/@dr_someone"
    entries = {"M-1": _entry("M-1", "Alpha", [("instagram", "https://www.instagram.com/dr.someone/", "sns")], site=yt, flags=("blog_only",)),
               "M-2": _entry("M-2", "Beta", [("instagram", "https://www.instagram.com/beta/", "sns"), ("line", "https://lin.ee/b", "consult")],
                             site=yt + "2", flags=("blog_only",))}
    d = cc.annotate(entries, hashes=set())
    assert [c["type"] for c in d["M-1"]["channels"]] == ["tel"]          # 원장 개인 계정일 수 있어 등록 전화로
    assert [c["type"] for c in d["M-2"]["channels"]] == ["line"]         # 앱 채널은 그대로


def test_not_collected_entries_are_never_included():
    e = _entry("M-1", "Alpha")
    del e["site"]
    assert not cc.annotate({"M-1": e}, hashes=set())["M-1"]["included"]


# ---- 층화 표본·검증 → 표시 ----

def _save(entries):
    common.save_json(cc.registry_file(), {"as_of": "10. 2026", "hospitals": [], "facilitators": []})
    common.save_json(cc.contacts_file(), {"entries": entries})


def test_korean_registry_matches_get_their_own_stratum_and_sample(cdir):
    entries = {f"M-{i:03d}": _entry(f"M-{i:03d}", f"Clinic {i:03d}", [("kakao", f"https://pf.kakao.com/_{i}", "booking")]) for i in range(3)}
    entries["M-001"]["match"]["signals"] = ["ko_registry", "phone"]
    entries["M-002"]["match"]["signals"] = ["address", "name"]
    _save(entries)
    d = cc.annotate(entries, hashes=set())
    assert d["M-001"]["stratum"] == "match_ko" and d["M-000"]["stratum"] == "booking_messenger"
    assert d["M-002"]["stratum"] == "match_name"
    data = common.load_json(cc.sample(seed=1, strata={"match_ko"}))
    assert list(data["items"]) == ["M-001"]                                        # 새 층만 뽑는다
    cc.mark("M-001", "ok")
    assert cc.verify_state()["strata"].keys() == {"match_ko"}


def test_naver_local_search_finds_homepage_only_on_same_name_and_address(cdir, monkeypatch):
    monkeypatch.setenv("NAVER_CLIENT_ID", "x")
    monkeypatch.setenv("NAVER_CLIENT_SECRET", "y")
    hira = {"name": "가람성형외과의원", "addr": "서울특별시 강남구 압구정로 338, 3층 (신사동)", "sido": "서울", "district": "강남구 신사동"}
    items = [{"title": "<b>가람</b>피부과", "roadAddress": "서울특별시 강남구 압구정로 338", "link": "https://other.example"},  # 같은 건물 다른 병원
             {"title": "<b>가람성형외과</b>", "roadAddress": "서울특별시 강남구 압구정로 340", "link": "https://wrong.example"},  # 다른 주소
             {"title": "<b>가람성형외과</b>", "roadAddress": "서울특별시 강남구 압구정로 338", "link": "https://www.instagram.com/garam/"},
             {"title": "<b>가람성형외과</b>", "roadAddress": "서울특별시 강남구 압구정로 338", "link": "https://m.place.naver.com/hospital/1"},
             {"title": "<b>가람성형외과</b>", "roadAddress": "서울특별시 강남구 압구정로 338 3층", "link": "https://garam.example"}]
    asked = []
    monkeypatch.setattr(cc, "_naver_search", lambda q: asked.append(q) or items)
    assert cc.naver_site(hira) == "https://garam.example" and asked == ["가람성형외과의원 강남구"]
    e = _entry("M-001", "Garam", site="")
    e["hira"] = {**e["hira"], **hira, "url": ""}
    entries = {"M-001": e, "M-002": _entry("M-002", "Has Site", [("kakao", "https://pf.kakao.com/_h", "consult")])}
    _save(entries)
    assert cc.naver_sites() == {"found": 1}                                       # 홈페이지를 아는 곳은 묻지 않는다
    saved = cc.load_entries()["M-001"]
    assert saved["naver"]["url"] == "https://garam.example" and "checked_at" not in saved   # 다음 collect 가 읽는다
    assert cc.website_for(saved) == "https://garam.example" and cc.naver_sites() == {}      # 30일 안에는 다시 묻지 않는다
    saved["site"] = {"url": "https://garam.example", "status": "ok", "flags": [], "procedures": {},
                     "channels": [{"type": "kakao", "url": "https://pf.kakao.com/_g", "role": "consult", "found_on": "x", "how": "link"}]}
    assert cc.annotate({"M-001": saved}, hashes=set())["M-001"]["stratum"] == "naver_site"   # 따로 검증
    only_ig = [it for it in items if "instagram" in it["link"]]
    monkeypatch.setattr(cc, "_naver_search", lambda q: only_ig)
    assert cc.naver_site(hira) == "https://www.instagram.com/garam/"               # 홈페이지가 없으면 채널 링크


def test_naver_listed_channel_and_newer_homepage_are_collected(cdir, monkeypatch):
    # A: 네이버에 올린 링크가 카카오 채널 → 사이트로 읽지 않고 채널로
    a = _entry("M-001", "Alpha", site="")
    a["hira"]["url"] = ""
    a["naver"] = {"url": "https://pf.kakao.com/_alpha", "checked_at": "2026-12-18T00:00:00+00:00"}
    # B: 공공데이터의 옛 사이트엔 채널이 없고, 네이버에 올린 새 홈페이지에 LINE 이 있다
    b = _entry("M-002", "Beta", site="https://old.example")
    b["naver"] = {"url": "https://new.example", "checked_at": "2026-12-18T00:00:00+00:00"}
    for e in (a, b):
        e.pop("checked_at")
    _save({"M-001": a, "M-002": b})
    common.save_json(cc.hira_file(), {"rows": {}})
    monkeypatch.setattr(cc, "rebuild", lambda *x, **k: cc.load_entries())
    pages = {"https://old.example": "<html><body>Old clinic</body></html>",
             "https://new.example": '<html><body><a href="https://lin.ee/beta">LINE 상담</a></body></html>'}
    asked = []
    cc.set_fetcher(lambda url: asked.append(url) or (200, url, pages.get(url.rstrip("/"), "")))
    monkeypatch.setattr(cc, "_robots", lambda url: type("R", (), {"can_fetch": lambda *a: True})())
    cc.collect(workers=1)
    assert cc.website_for(cc.load_entries()["M-001"]) == "" and not any("kakao" in u for u in asked)
    d = cc.annotate(cc.load_entries(), hashes=set())
    assert [c["url"] for c in d["M-001"]["channels"]] == ["https://pf.kakao.com/_alpha"]
    assert [c["url"] for c in d["M-002"]["channels"]] == ["https://lin.ee/beta"]
    assert d["M-001"]["stratum"] == d["M-002"]["stratum"] == "naver_channel"       # 새 출처는 따로 검증 전까지 숨김
    assert cc.public()["list"] == []


def test_wilson_upper_bound():
    assert cc.wilson_upper(0, 30) == pytest.approx(0.1135, abs=1e-3)   # 오류 0 이어도 30개면 상한 약 11%
    assert cc.wilson_upper(1, 30) > cc.MAX_ERROR
    assert cc.wilson_upper(0, 0) == 1.0


def test_sample_is_reproducible_and_census_for_small_strata(cdir):
    booking = [("naver_booking", "https://booking.naver.com/booking/13/bizes/{}", "booking")]
    entries = {f"M-{i:03d}": _entry(f"M-{i:03d}", f"Clinic {i:03d}", [(t, u.format(i), r) for t, u, r in booking]) for i in range(40)}
    entries["M-900"] = _entry("M-900", "Solo", [("instagram", "https://www.instagram.com/solo/", "sns")])
    _save(entries)
    a = common.load_json(cc.sample(seed=7))
    b = common.load_json(cc.sample(seed=7))
    assert a["items"].keys() == b["items"].keys() and a["seed"] == 7               # 시드로 다시 뽑을 수 있다
    assert a["sizes"] == {"booking_page": 40, "sns_only": 1}
    assert sum(it["stratum"] == "booking_page" for it in a["items"].values()) == 30   # 큰 층은 30개
    assert a["items"]["M-900"]["census"] is True                                       # 작은 층은 전수
    assert len(cc.verify_files()) == 2                                                 # 같은 날 두 번 뽑으면 다른 파일


def test_only_verified_strata_are_public(cdir):
    entries = {"M-1": _entry("M-1", "Alpha", [("kakao", "https://pf.kakao.com/_a", "booking")]),
               "M-2": _entry("M-2", "Beta", [("kakao", "https://pf.kakao.com/_b", "booking")]),
               "M-3": _entry("M-3", "Gamma", [("instagram", "https://www.instagram.com/g/", "sns")])}
    _save(entries)
    assert cc.public()["list"] == []                                  # 검증 전에는 아무것도 내지 않는다
    cc.sample(seed=1)
    assert cc.public()["list"] == []                                  # 다 보기 전에도
    cc.mark("M-1", "ok")
    cc.mark("M-2", "bad", "대행업체 채널")
    cc.mark("3", "ok")
    pub = cc.public()
    assert [x["no"] for x in pub["list"]] == ["M-1", "M-3"]           # 전수 층: 틀린 곳만 숨기고 나머지는 낸다
    assert pub["by_hira"]["hM-1"]["name_en"] == "Alpha" and pub["list"][0]["channels"][0]["type"] == "kakao"
    assert "확인 안 한 곳" in cc.verify_list() and "M-2" not in cc.verify_list().split("확인 안 한 곳")[1]


def test_big_stratum_with_an_error_is_hidden(cdir):
    entries = {f"M-{i:03d}": _entry(f"M-{i:03d}", f"Clinic {i:03d}", [("kakao", f"https://pf.kakao.com/_{i}", "booking")]) for i in range(25)}
    _save(entries)
    data = common.load_json(cc.sample(seed=3))
    for n, no in enumerate(data["items"], 1):
        cc.mark(no, "bad" if n == 1 else "ok")
    state = cc.verify_state()["strata"]["booking_messenger"]
    assert state["errors"] == 1 and not state["pass"]                 # 25곳 → 25개 표본 (전수 아님), 오류 1 → 상한 5% 넘음
    assert cc.public()["list"] == []
    with pytest.raises(cc.ContactError):
        cc.mark("M-000", "maybe")


def test_rebuild_drops_hospitals_no_longer_registered(cdir):
    common.save_json(cc.contacts_file(), {"entries": {"M-OLD": _entry("M-OLD", "Gone")}})
    reg = {"as_of": "11. 2026", "hospitals": [{"no": "M-1", "name_en": "Alpha", "region": "Seoul", "websites": ["https://alpha.example"],
                                               "address": "509, Gangnam-daero, Seoul", "email": "", "tel": "+82-02-111-2222", "type": "Clinic"}]}
    hira = {clinics.clinic_id({"name": "알파의원", "addr": "서울특별시 서초구 강남대로 509"}):
            _hira("알파의원", "서울특별시 서초구 강남대로 509", "02-111-2222", "https://alpha.example")}
    entries = cc.rebuild(reg, hira)
    assert list(entries) == ["M-1"] and entries["M-1"]["match"]["status"] == "certain"
    assert entries["M-1"]["hira"]["name"] == "알파의원"


def test_collect_keeps_going_when_one_site_fails(cdir, monkeypatch):
    reg = {"as_of": "10. 2026", "hospitals": [
        {"no": "M-1", "name_en": "Alpha", "region": "Seoul", "websites": ["https://alpha.example"], "address": "", "email": "",
         "tel": "+82-02-111-1111", "type": "Clinic"},
        {"no": "M-2", "name_en": "Beta", "region": "Seoul", "websites": ["https://beta.example"], "address": "", "email": "",
         "tel": "+82-02-222-2222", "type": "Clinic"},
        {"no": "M-3", "name_en": "Gamma Dental", "region": "Seoul", "websites": ["https://gamma.example"], "address": "", "email": "",
         "tel": "+82-02-333-3333", "type": "Dentistry Clinic"}]}
    common.save_json(cc.registry_file(), reg)
    common.save_json(cc.hira_file(), {"rows": {}})
    seen = []

    def fake_site(url, terms):
        seen.append(url)
        if "alpha" in url:
            raise RuntimeError("boom")
        return {"url": url, "status": "ok", "flags": [], "channels": [], "procedures": {}, "pages": [url]}

    monkeypatch.setattr(cc, "collect_site", fake_site)
    assert cc.collect() == {"error": 1, "ok": 1}
    entries = cc.load_entries()
    assert "checked_at" not in entries["M-1"] and entries["M-2"]["checked_at"]       # 실패한 곳은 다음 실행에서 다시
    assert all("gamma" not in u for u in seen)                                        # 치과는 모으지 않는다
    assert cc.collect() == {"error": 1}                                               # 30일 안에 본 곳은 건너뛴다


def test_robots_blocked_site_is_its_own_flag():
    e = _entry("M-1", "Alpha", status="robots", email="intl@alpha.example")
    d = cc.annotate({"M-1": e}, hashes=set())["M-1"]
    assert "robots" in d["flags"] and "site_down" not in d["flags"] and d["stratum"] == "site_down"
    assert [c["type"] for c in d["channels"]] == ["tel", "email"]


def test_compressed_responses_are_inflated():
    import gzip
    import zlib
    page = b"<html>" + "예약 ".encode() * 2000 + b"</html>"
    assert cc._inflate(gzip.compress(page), "gzip") == page
    assert cc._inflate(zlib.compress(page), "deflate") == page
    raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    assert cc._inflate(raw_deflate.compress(page) + raw_deflate.flush(), "deflate") == page
    assert page.startswith(cc._inflate(gzip.compress(page)[:200], "gzip"))     # 잘린 응답도 푼 데까지
    assert cc._inflate(page, "") == page


def _reg(n):
    return {"as_of": "10. 2026", "hospitals": [
        {"no": f"M-{i}", "name_en": f"Clinic {i}", "region": "Seoul", "websites": [f"https://c{i}.example"], "address": "",
         "email": "", "tel": f"+82-02-700-{i:04d}", "type": "Clinic"} for i in range(n)]}


def test_closed_sites_are_retried_next_run(cdir, monkeypatch):
    common.save_json(cc.registry_file(), _reg(2))
    common.save_json(cc.hira_file(), {"rows": {}})
    monkeypatch.setattr(cc, "collect_site", lambda url, terms: {
        "url": url, "status": "site_down" if "c0" in url else "ok", "http": 404 if "c0" in url else 200,
        "flags": [], "channels": [], "procedures": {}, "pages": []})
    assert cc.collect() == {"site_down": 1, "ok": 1}
    entries = cc.load_entries()
    assert entries["M-0"]["site"]["status"] == "site_down" and "checked_at" not in entries["M-0"]
    assert cc.collect() == {"site_down": 1}                                           # 닫힌 곳만 다시 본다


def test_collect_stops_when_our_connection_is_down(cdir, monkeypatch):
    common.save_json(cc.registry_file(), _reg(8))
    common.save_json(cc.hira_file(), {"rows": {}})
    monkeypatch.setattr(cc, "NET_DOWN", 3)
    monkeypatch.setattr(cc, "collect_site", lambda url, terms: {
        "url": url, "status": "site_down", "http": 0, "flags": [], "channels": [], "procedures": {}, "pages": []})
    with pytest.raises(cc.ContactError, match="연결 실패"):
        cc.collect(workers=1)
    assert not any("checked_at" in e for e in cc.load_entries().values())             # 닫힘으로 잘못 적지 않는다


def test_registry_crawl_resumes_after_connection_loss(cdir):
    pages = {cc.REGISTRY: reg_page([reg_item("M-1", "Alpha", tel="+82-02-111-2222")], last=2),
             cc.REGISTRY + "?curPage=2": reg_page([reg_item("M-2", "Beta", tel="+82-02-333-4444")], last=2),
             cc.FACILITATORS: reg_page([reg_item("A-1", "Gamma Agency", tel="+82-010-5555-6666")], last=2),
             cc.FACILITATORS + "?curPage=2": reg_page([reg_item("A-2", "Delta Agency", tel="+82-010-7777-8888")], last=2)}
    down = {cc.FACILITATORS + "?curPage=2"}
    asked = []
    cc.set_fetcher(lambda url: asked.append(url) or ((0, url, "") if url in down else (200, url, pages[url])))
    with pytest.raises(cc.ContactError, match="이어서"):
        cc.refresh_registry()
    cached = " ".join(p.read_text(encoding="utf-8") for p in cc.pages_dir().rglob("*.json"))
    assert "Alpha" in cached and "5555" not in cached and "Gamma" not in cached      # 유치업자 쪽은 해시만 저장
    down.clear()
    asked.clear()
    data = cc.refresh_registry()
    assert asked == [cc.FACILITATORS + "?curPage=2"]                                 # 받은 쪽은 다시 받지 않는다
    assert len(data["hospitals"]) == 2 and data["facilitator_count"] == 2 and not cc.pages_dir().exists()


def test_hira_pages_small_and_retried(cdir, monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_KEY", "k")
    calls = []

    def fake_get(params):
        calls.append(params)
        if len(calls) == 1:
            raise clinics.ClinicDataError("timed out")
        item = {"yadmNm": f"의원{params['pageNo']}{params['dgsbjtCd']}", "addr": "서울", "clCdNm": "의원", "telno": "", "hospUrl": ""}
        return {"totalCount": 150, "items": {"item": [item]}}

    monkeypatch.setattr(clinics, "_get", fake_get)
    rows = cc.refresh_hira()
    assert calls[0]["numOfRows"] == cc.HIRA_ROWS == 100
    assert len(rows) == 4 and len(calls) == 5                                    # 과목마다 2쪽 + 처음 실패 한 번 다시


# ---- 정기 실행 (2026-12-07) ----

from datetime import date as _date


def test_monthly_refresh_runs_on_second_monday_only_once(cdir):
    calls = []
    run = lambda: calls.append(1) or ["done"]
    assert cc.scheduled(_date(2027, 1, 4), run, lambda: ("x", 1)) == (0, [])          # 첫째 월요일 → 점검만 (기록 없음·목록 없음 → 조용)
    assert cc.scheduled(_date(2027, 1, 11), run, lambda: ("x", 1)) == (0, ["done"])   # 둘째 월요일
    assert cc.scheduled(_date(2027, 1, 12), run, lambda: ("x", 1)) == (0, [])
    assert len(calls) == 1


def test_failed_refresh_retries_daily_then_alerts_on_third_day(cdir):
    def boom():
        raise cc.ContactError("심평원 시간 초과")
    assert cc.scheduled(_date(2027, 1, 11), boom) == (0, [])
    assert cc.scheduled(_date(2027, 1, 12), boom) == (0, [])
    assert cc.scheduled(_date(2027, 1, 13), boom) == (0, [])
    code, lines = cc.scheduled(_date(2027, 1, 14), boom)
    assert code == 1 and "2027-01-11" in lines[0] and "심평원 시간 초과" in lines[0]
    assert cc.scheduled(_date(2027, 1, 15), boom) == (0, [])                          # 이번 달은 포기 — 다음 날 다시 안 함


def test_retry_success_clears_retry(cdir):
    def boom():
        raise cc.ContactError("x")
    cc.scheduled(_date(2027, 1, 11), boom)
    assert cc.scheduled(_date(2027, 1, 12), lambda: ["ok"]) == (0, ["ok"])
    assert "retry" not in common.load_json(cc.schedule_file())


def test_biweekly_check_alerts_only_when_list_date_changes(cdir):
    common.save_json(cc.registry_file(), {"as_of": "10. 2026", "hospitals": []})
    heads = iter([("10. 2026", 736), ("11. 2026", 740)])
    head = lambda: next(heads)
    assert cc.scheduled(_date(2026, 12, 21), None, head) == (0, [])                   # 같은 기준 → 조용
    assert cc.scheduled(_date(2026, 12, 28), None, head) == (0, [])                   # 14일 안 지남 → 안 읽음
    code, lines = cc.scheduled(_date(2027, 1, 4), None, head)
    assert code == 0 and "10. 2026 → 11. 2026" in lines[0]
    hist = common.load_json(cc.schedule_file())["history"]
    assert [h["kind"] for h in hist] == ["check", "check"]


def test_check_period_ends_with_one_summary(cdir):
    common.save_json(cc.schedule_file(), {"history": [
        {"date": "2027-05-10", "kind": "refresh", "as_of": "4. 2027"},
        {"date": "2027-05-24", "kind": "check", "as_of": "5. 2027"}]})
    code, lines = cc.scheduled(_date(2027, 6, 21), None, lambda: pytest.fail("점검 기간 끝"))
    assert code == 0 and "6개월 끝" in lines[0] and "2027-05-24 check → 5. 2027" in lines[0]
    assert cc.scheduled(_date(2027, 6, 28), None, lambda: pytest.fail("점검 기간 끝")) == (0, [])


def test_registry_head_reads_list_date_and_last_page(cdir):
    cc.set_fetcher(lambda url: (200, url, reg_page([reg_item(1, "A")], last=736)))
    assert cc.registry_head() == ("10. 2026", 736)


def test_naver_channels_wait_for_verification_without_hiding_the_clinic(cdir):
    e = _entry("M-001", "Alpha", [("instagram", "https://www.instagram.com/alpha/", "sns")])
    e["site"]["channels"].append({"type": "kakao", "url": "https://pf.kakao.com/_a", "role": "consult",
                                  "found_on": "naver_local", "how": "naver", "context": ""})
    _save({"M-001": e})
    assert cc.annotate(cc.load_entries(), hashes=set())["M-001"]["stratum"] == "naver_channel"
    path = cc.sample(seed=1, strata={"sns_only"})                    # 네이버 채널을 빼면 원래 층 (sns_only) — 이미 통과
    common.save_json(path, {**common.load_json(path), "items": {"M-001": {
        "stratum": "sns_only", "census": True, "result": "ok", "note": "", "snapshot": {"channels": []}}}})
    cc._cache.clear()
    assert [c["type"] for c in cc.public()["list"][0]["channels"]] == ["instagram"]   # 검증 전: 전처럼 보이고 카카오는 아직
    cc.sample(seed=1, strata={"naver_channel"})
    cc.mark("M-001", "ok")
    cc._cache.clear()
    assert [c["type"] for c in cc.public()["list"][0]["channels"]] == ["kakao"]        # 검증 뒤: 상담 채널이 앞
