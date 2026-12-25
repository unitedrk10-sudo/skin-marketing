"""01 → 02 → 02b → 03 흐름을 가짜 LLM·가짜 웹 응답으로 검증한다 (네트워크·API 키 불필요)."""

import importlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections import Counter
from pathlib import Path

import pytest

from pipeline import common, llm, web

topics_mod = importlib.import_module("pipeline.01_topics")
draft_mod = importlib.import_module("pipeline.02_draft")
REAL_HERMES_SEND = importlib.import_module("pipeline.worker").hermes_send  # 자동 픽스처가 바꾸기 전 (보낼 방 전달 시험용)
review_mod = importlib.import_module("pipeline.02b_auto_review")
human_mod = importlib.import_module("pipeline.03_review")

URL = "https://pubmed.ncbi.nlm.nih.gov/12345/"
DISCLOSURE = "This article was produced with AI assistance and is based on publicly available sources. It is not medical advice."

TOPICS = {"topics": [
    {"title": "What is Rejuran?", "axis": "procedure", "angle": "How salmon DNA boosters work", "why_now": "trend",
     "keywords": ["rejuran"], "hook": "Salmon DNA on your face?", "has_price": False, "sources": []},
    {"title": "Skin booster price range", "axis": "price_guide", "angle": "Korea vs US", "why_now": "search",
     "keywords": ["price"], "hook": "Why so different?", "has_price": True, "sources": []},
]}
QUOTE = "Polynucleotide injections fact"  # ok_fetch 페이지에 들어 있는 문구
FACTS = {"facts": [
    {"id": f"F{i + 1}", "text": f"Polynucleotide injections fact {i}", "url": URL, "source_title": "PubMed", "kind": "mechanism"}
    for i in range(6)
] + [{"id": "F9", "text": "no url fact", "url": "", "source_title": ""}]}


def script(voice="Rejuran uses polynucleotides.", fact_ids=("F1",), disclosure="AI-generated content"):
    return {"title": "What is Rejuran? 45s explainer", "hook": "Salmon DNA on your face?",
            "lines": [{"voice": voice, "caption": "Polynucleotides", "visual": "macro", "fact_ids": list(fact_ids)}],
            "on_screen_disclosure": disclosure, "hashtags": ["#kbeauty"], "estimated_seconds": 45}


def blog(markdown=None):
    return {"title": "Rejuran explained", "meta_description": "What it is", "slug": "rejuran",
            "markdown": markdown or f"# Rejuran\n\nIt uses polynucleotides [F1]. Results vary; ask a licensed doctor.\n\n{DISCLOSURE}"}


class FakeLLM:
    """responses["research"] 의 사실(url 별)로 출처 후보를 만들고, 작성 단계는 그 사실 + shortform + blog 를 돌려준다.
    작성 결과를 통째로 바꾸려면 responses["write"] 를 넣는다."""

    def __init__(self):
        self.responses = {
            "topics": TOPICS, "research": FACTS, "shortform": script(), "blog": blog(),
            "source_check": {"results": [{"id": "F1", "verdict": "supported", "evidence": "..."}]},
            "cross_review": {"findings": [], "overall": "fine"},
        }
        self.calls = []

    def response(self, stage):
        facts = self.responses["research"]["facts"]
        if stage == "sources" and "sources" not in self.responses:
            return {"sources": [{"url": f["url"], "title": f.get("source_title", "")} for f in facts if f.get("url")]}
        if stage in ("write", "write_search"):
            return self.responses.get("write") or {
                "facts": [{**f, "quote": QUOTE} for f in facts],
                "shortform": self.responses["shortform"], "blog": self.responses["blog"]}
        return self.responses[stage]

    def __call__(self, stage, cfg, system, prompt):
        self.calls.append((stage, prompt))
        data = json.loads(json.dumps(self.response(stage)))  # 호출마다 새 사본 (작성 결과를 코드가 고친다)
        return llm.LLMResult(text=json.dumps(data), model=f"fake-{cfg.get('model', cfg['provider'])}", stage=stage)


_real_stage_config = llm.stage_config


def _external_stage_config(stage):
    """검수 단계를 Claude Code 외부 검수(02c, 선택 기능)로 시험 — 기본 설정은 Gemini API 검수."""
    if stage in ("source_check", "cross_review"):
        return {"provider": llm.EXTERNAL}
    return _real_stage_config(stage)


def ok_fetch(url):
    return 200, "Polynucleotide injections fact " * 20


@pytest.fixture(autouse=True)
def no_real_telegram(monkeypatch):
    """테스트가 실제 hermes send 로 텔레그램에 보내지 않게 한다 (기본: 보내기 실패 → 한 메시지 + 첨부 방식)."""
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda text, target=None: False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SKIN_CONTENT_DIR", str(tmp_path / "content"))
    monkeypatch.setenv("SKIN_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("SKIN_SPONSORS_FILE", str(tmp_path / "sponsors.yaml"))  # 기본: 스폰서 없음
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)  # 워커가 실제 Gemini TTS 로 렌더링하지 않게
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)  # 영상·표지 사진 검색도 네트워크 없이
    monkeypatch.delenv("PEXELS_API_KEY", raising=False)
    monkeypatch.delenv("THREADS_ACCESS_TOKEN", raising=False)  # 이 PC 에 연결된 실제 Threads 토큰을 쓰지 않게
    for k in ("THREADS_APP_ID", "THREADS_APP_SECRET", "CF_API_TOKEN", "CF_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN",
              "CLOUDFLARE_ACCOUNT_ID", "X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.delenv(k, raising=False)  # 셸에 .env 를 불러 둔 상태로 테스트해도 실제 API 를 부르지 않게
    monkeypatch.setenv("THREADS_TOKEN_FILE", str(tmp_path / "threads_token.json"))
    monkeypatch.setattr(importlib.import_module("pipeline.site"), "publish_schedule", lambda: None)  # 기본: 승인 즉시 게시
    monkeypatch.setattr(importlib.import_module("pipeline.affiliates"), "product_status",
                        lambda pid: {"status": "ok"})  # 올리브영 제품 확인도 네트워크 없이 (기본: 판매 중)
    for name in ("pipeline.02b_auto_review", "pipeline.03_review", "pipeline.translate"):  # 기본: 숏폼 켠 상태로 시험
        monkeypatch.setattr(importlib.import_module(name), "shortform_on", lambda: True)
    monkeypatch.setattr(importlib.import_module("pipeline.experiment"), "config",
                        lambda: {"schedule": []})  # 실제 실험 일정이 워커 테스트에 끼지 않게
    fake = FakeLLM()
    fake.responses["translate"] = {}  # 검수용 번역: 기본은 실패 → 영어 원문 (번역 테스트에서 따로 넣는다)
    llm.set_backend(fake)
    web.set_fetcher(ok_fetch)  # 출처 페이지 수집도 네트워크 없이
    yield fake
    llm.set_backend(None)
    web.set_fetcher(None)


def make_draft(env, **overrides):
    common.save_json(common.content_dir("topics") / "2026-W40.json", TOPICS)
    env.responses.update(overrides)
    return draft_mod.create("2026-W40", 1, TOPICS["topics"][0])


# ---- 프롬프트 ----

@pytest.mark.parametrize("name", ["topic_research", "source_search", "write_draft", "cross_review"])
def test_generation_prompts_include_rules(name):
    text = common.read_prompt(name)
    assert "{{rules}}" in text
    rules = common.read_prompt("_rules")
    assert "source URL" in rules and "clinic" in rules and "AI-generated" in rules


def test_render_rejects_missing_variables():
    with pytest.raises(KeyError):
        common.render("{{a}} {{b}}", a="x")


def test_render_leaves_braces_inside_values_alone():
    # 출처 페이지 본문에 템플릿 자리표시자가 있어도 누락으로 보지 않고, 다른 변수로 치환하지도 않는다 (2026-11-05)
    page = "Ships to {{dlvyCntryName}}. {{rules}}"
    out = common.render("{{rules}}\nPAGE: {{page}}", rules="R", page=page)
    assert out == "R\nPAGE: Ships to {{dlvyCntryName}}. {{rules}}"
    out = common.render("{{n}}", n={"a": 1})
    assert out == '{"a": 1}'


def test_parse_json_handles_fences_and_prose():
    assert common.parse_json('Here:\n```json\n{"a": 1}\n```') == {"a": 1}
    assert common.parse_json('sure {"a": [1, 2]} done') == {"a": [1, 2]}


def test_llm_stage_models_come_from_config():
    assert llm.stage_config("sources")["provider"] == "gemini" and llm.stage_config("sources")["search"]
    assert llm.stage_config("write")["provider"] == llm.CLAUDE_CLI and llm.stage_config("write")["tools"] == []
    # claude_cli 단계는 모두 모델이 정해져 있다 — Claude Code 기본 모델이 바뀌어도 운영이 멈추지 않게 (2026-11-18)
    cli = [s for s, c in common.load_yaml("models.yaml")["stages"].items() if c.get("provider") == llm.CLAUDE_CLI]
    assert cli and all(llm.stage_config(s)["model"] for s in cli)
    assert set(llm.stage_config("write_search")["tools"]) == {"WebSearch", "WebFetch"}
    assert not llm.is_external("cross_review") and not llm.is_external("source_check")


def test_gemini_stages_use_no_deprecated_parameters():
    """Gemini 공지(2026-10): 다음 모델부터 temperature·top_p·top_k·thinking_budget 은 400 오류 — thinking(level)만."""
    for name, cfg in common.load_yaml("models.yaml")["stages"].items():
        assert not {"temperature", "top_p", "top_k", "thinking_budget"} & set(cfg), name
        assert cfg.get("thinking", "low") in ("minimal", "low", "medium", "high"), name


def test_writing_and_review_use_different_vendors():
    """기획서 6-0: 같은 회사 모델이 쓰고 검수하지 않는다 (작성 Claude ↔ 검수 Gemini)."""
    vendor = {"claude_cli": "anthropic", "claude_code": "anthropic", "anthropic": "anthropic", "gemini": "google"}
    writers = {vendor[llm.stage_config(s)["provider"]] for s in ("write", "write_search", "shorts_write", "reddit_answer", "reddit_direct", "data_note_write", "reels_translate")}
    reviewers = {vendor[llm.stage_config(s)["provider"]] for s in ("source_check", "cross_review", "pick_opener", "shorts_review", "reddit_review", "data_note_review", "reels_review")}
    assert writers.isdisjoint(reviewers)


def test_external_stage_is_never_called_as_api(monkeypatch):
    monkeypatch.setattr(llm, "stage_config", _external_stage_config)
    with pytest.raises(llm.LLMError):
        llm.generate("cross_review", "x")


# ---- 01 / 02 ----

def test_topics_saved_and_message(env):
    data = topics_mod.build("2026-W40", 2)
    assert [t["title"] for t in data["topics"]] == ["What is Rejuran?", "Skin booster price range"]
    msg = topics_mod.telegram_message("2026-W40", data["topics"])
    assert "1. What is Rejuran?" in msg and "💲가격" in msg


def test_draft_created_with_sourced_facts_only(env):
    draft_id = make_draft(env)
    path = common.content_dir("drafts") / draft_id
    draft = common.load_draft(path)
    assert draft_id == "2026-W40-01-what-is-rejuran"
    assert [f["id"] for f in draft["facts"]] == ["F1", "F2", "F3", "F4", "F5", "F6"]  # 출처 없는 F9 제외
    assert all(f["url"] == URL and f["quote"] == QUOTE for f in draft["facts"])
    assert draft["sources"] == [{"id": "S1", "url": URL, "title": "PubMed"}] and draft["writer"]
    assert (path / "script.md").exists() and (path / "blog.md").exists()
    # 출처가 MIN_SOURCES 보다 적으면 작성 모델이 추가 검색까지 하는 단계로
    assert [c[0] for c in env.calls] == ["sources", "write_search"]
    # 작성 프롬프트에는 받아 둔 페이지 본문과 규칙이 들어간다
    write_prompt = env.calls[1][1]
    assert URL in write_prompt and QUOTE in write_prompt and "NON-NEGOTIABLE CONTENT RULES" in write_prompt


def test_revise_keeps_identity_and_records_note(env):
    draft_id = make_draft(env)
    draft_mod.revise(draft_id, "가격 출처 다시")
    draft = common.load_draft(common.content_dir("drafts") / draft_id)
    assert draft["id"] == draft_id and draft["revisions"][0]["note"] == "가격 출처 다시"
    assert all("가격 출처 다시" in p for _, p in env.calls[-2:])  # 출처 찾기·작성 프롬프트에 수정 요청 반영


def test_parse_pick():
    assert draft_mod.parse_pick("1, 3", 5) == [1, 3]
    with pytest.raises(ValueError):
        draft_mod.parse_pick("7", 5)


def write_result(facts, **kw):
    return {"facts": facts, "shortform": kw.get("shortform", script()), "blog": kw.get("blog", blog())}


def test_grounding_redirects_fetched_at_real_source_urls(env):
    redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"
    resolved = {f"{redirect}{i}": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{i}/" for i in range(5)}  # 5번은 해석 실패
    env.responses["sources"] = {"sources": [{"url": f"{redirect}{i}", "title": f"t{i}"} for i in range(6)]}
    env.responses["write"] = write_result([{"id": f"F{i + 1}", "source": f"S{i + 1}", "quote": QUOTE, "text": f"fact {i}"}
                                           for i in range(5)])
    web.set_resolver(resolved.get)
    try:
        draft = common.load_draft(common.content_dir("drafts") / make_draft(env))
    finally:
        web.set_resolver(None)
    assert [s["url"] for s in draft["sources"]] == list(resolved.values())  # 만료되는 리디렉션 주소는 쓰지 않는다
    assert [f["url"] for f in draft["facts"]] == list(resolved.values())
    assert env.calls[-1][0] == "write"  # 출처가 충분하면 추가 검색 없이 작성


def test_sources_drop_clinic_sites_and_dead_pages(env):
    pages = {"https://www.aad.org/a": (200, QUOTE * 30), "https://gangnam-derma-clinic.com/rejuran": (200, QUOTE * 30),
             "https://news.example/gone": (404, ""), "https://js-only.example/": (200, "Loading..."),
             "https://www.mayoclinic.org/b": (200, QUOTE * 30)}
    web.set_fetcher(lambda url: pages.get(url, (0, "")))
    sources = draft_mod.fetch_sources([{"url": u, "title": ""} for u in pages] + [{"url": "https://www.aad.org/a", "title": "dup"}])
    assert [s["url"] for s in sources] == ["https://www.aad.org/a", "https://www.mayoclinic.org/b"]
    assert [s["id"] for s in sources] == ["S1", "S2"]


def test_facts_kept_only_when_quote_is_on_the_page(env):
    sources = [{"id": "S1", "url": URL, "title": "PubMed", "text": "Downtime is usually 1-3 days with mild swelling. " * 3}]
    facts = draft_mod.verify_facts([
        {"id": "F1", "source": "S1", "quote": "Downtime is usually 1-3 days with mild swelling", "text": "ok"},
        {"id": "F2", "source": "S1", "quote": "Downtime is usually 5-7 days", "text": "number changed"},  # 페이지에 없음
        {"id": "F3", "source": "S9", "quote": "Downtime is usually 1-3 days", "text": "unknown source"},
        {"id": "F1", "source": "S1", "quote": "Downtime is usually 1-3 days with mild swelling", "text": "duplicate id"},
        {"id": "F4", "source": "S1", "quote": "1-3 days", "text": "quote too short"},
    ], sources)
    assert [(f["id"], f["text"]) for f in facts] == [("F1", "ok")]
    assert facts[0]["url"] == URL and facts[0]["source_title"] == "PubMed"


def test_revision_keeps_the_sources_the_last_draft_cited():
    """수정은 출처를 새로 검색한다 — 인용했던 출처가 빠지면 그 내용이 통째로 사라진다 (2026-12-10)."""
    draft_mod = importlib.import_module("pipeline.02_draft")
    old = {"blog": {"markdown": "Numbing cream is applied for 30 minutes [F1]. It works [F2]."},
           "facts": [{"id": "F1", "url": "https://pmc.example/pain"},
                     {"id": "F2", "url": "https://pmc.example/how"},
                     {"id": "F9", "url": "https://pmc.example/unused"}],
           "sources": [{"url": "https://pmc.example/pain", "title": "Pain"},
                       {"url": "https://pmc.example/how", "title": "How"},
                       {"url": "https://pmc.example/unused", "title": "Unused"}]}
    assert [s["url"] for s in draft_mod.used_sources(old)] == ["https://pmc.example/pain", "https://pmc.example/how"]
    assert draft_mod.used_sources(None) == []
    assert "Numbing cream is applied" in draft_mod._previous(old)
    assert draft_mod._previous(None) == ""


def test_reference_list_is_dropped_from_fetched_page():
    """논문 끝 참고문헌은 사실이 없는데 본문의 30% 가까이 차지한다 (2026-12-10)."""
    body = "Safety Profile. Mild erythema resolved spontaneously. " * 200
    refs = "References 1. Arora G. Biorevitalization 2021 doi:10.1 " + "2. Kim S. Skin boosters 2022 doi:10.2 " * 60
    assert web.trim_references(body + refs) == body.rstrip()
    plain = "We follow the references below for sun care advice. " * 50
    assert web.trim_references(plain) == plain


def test_long_page_excerpt_keeps_safety_section():
    """논문의 방법·안전성 절은 뒤에 있다 — 앞에서 자르면 마취·이상반응을 못 본다 (2026-12-10)."""
    tail = "Mild events such as transient erythema resolved spontaneously without treatment."
    page = "intro. " * 4000 + tail + " end. " * 500
    assert len(page) > 12000
    out = web.excerpt(page, 12000)
    assert tail in out and len(out) <= 12000
    short = "no cue words here. " * 10
    assert web.excerpt(short, 12000) == short


def test_quote_matching_ignores_typography():
    page = "Patients may experience “mild” swelling —\nusually for 1–3 days."
    assert web.quote_in_page('Patients may experience "mild" swelling - usually for 1-3 days', page)
    assert not web.quote_in_page("Patients may experience severe swelling", page)


def test_writer_found_page_is_fetched_and_checked(env):
    extra = "https://www.fda.gov/rejuran-note"
    pages = {extra: (200, "The agency notes injections can cause bruising at the site. " * 12),
             "https://some-clinic-seoul.com/x": (200, "Injections can cause bruising at the site. " * 12)}
    web.set_fetcher(lambda url: pages.get(url, (0, "")))
    sources = []
    facts = draft_mod.verify_facts([
        {"id": "F1", "url": extra, "quote": "injections can cause bruising at the site", "text": "bruising"},
        {"id": "F2", "url": "https://some-clinic-seoul.com/x", "quote": "Injections can cause bruising at the site", "text": "clinic"},
    ], sources)
    assert [f["id"] for f in facts] == ["F1"] and [s["url"] for s in sources] == [extra]  # 병원 사이트는 받지 않는다


def test_sentences_citing_unverified_facts_are_repaired(env):
    good = [{"id": f"F{i}", "source": "S1", "quote": QUOTE, "text": f"fact {i}"} for i in range(1, 6)]
    bad = {"id": "F6", "source": "S1", "quote": "a sentence that is not on the page at all", "text": "made up"}
    env.responses["write"] = write_result(good + [bad], blog=blog(f"It works [F1]. It lasts years [F6].\n\n{DISCLOSURE}"))
    fake = env

    def backend(stage, cfg, system, prompt):
        if "removed some facts" in prompt:
            assert "F6" in prompt and "[F1] fact 1" in prompt and "[F6]" not in prompt.split("REMAINING FACTS")[1].split("CURRENT")[0]
            fake.calls.append(("repair", prompt))
            return llm.LLMResult(text=json.dumps({"shortform": script(), "blog": blog()}), model="fake", stage=stage)
        return fake(stage, cfg, system, prompt)

    llm.set_backend(backend)
    draft = common.load_draft(common.content_dir("drafts") / make_draft(env))
    assert [c[0] for c in fake.calls][-1] == "repair"
    assert "[F6]" not in draft["blog"]["markdown"] and [f["id"] for f in draft["facts"]] == ["F1", "F2", "F3", "F4", "F5"]


def test_no_repair_when_all_cited_facts_verified(env):
    make_draft(env)
    assert not any("removed some facts" in p for _, p in env.calls)


def test_medical_societies_are_not_clinic_sites():
    assert not web.is_clinic_host("https://www.plasticsurgery.org/cosmetic-procedures/laser-skin-resurfacing")
    assert web.is_clinic_host("https://www.seoul-plastic-surgery.co.kr/rejuran")


CONSULT = "The first visit starts with a consultation before any treatment is scheduled."


def _clinic_pages(n):
    return [{"id": f"C{i}", "url": f"https://clinic{i}.example/en/faq", "title": "FAQ", "text": f"Welcome. {CONSULT} " * 20}
            for i in range(1, n + 1)]


def test_practice_fact_needs_three_different_clinics():
    pages = _clinic_pages(3) + [{"id": "C4", "url": "https://clinic1.example/en/other", "title": "", "text": CONSULT * 20}]
    raw = [
        {"id": "F1", "kind": "practice", "text": "Many clinics start with a consultation.",
         "sources": [{"source": "C1", "quote": CONSULT}, {"source": "C2", "quote": CONSULT}, {"source": "C3", "quote": CONSULT}]},
        {"id": "F2", "kind": "practice", "text": "same clinic twice",  # C4 는 C1 과 같은 병원 → 2곳뿐
         "sources": [{"source": "C1", "quote": CONSULT}, {"source": "C4", "quote": CONSULT}, {"source": "C2", "quote": "not on page at all ok"}]},
        {"id": "F3", "source": "C1", "quote": CONSULT, "text": "single clinic as a normal source"},  # 병원 페이지는 일반 출처가 아니다
    ]
    facts = draft_mod.verify_facts(raw, [], pages)
    assert [f["id"] for f in facts] == ["F1"]
    assert facts[0]["kind"] == "practice" and len(facts[0]["urls"]) == 3 and facts[0]["source_title"] == "several clinic websites"


def test_clinic_pages_need_three_clinics_and_skip_sponsored(env):
    pages = {f"https://clinic{i}.example/faq": (200, CONSULT * 20) for i in range(1, 3)}
    web.set_fetcher(lambda url: pages.get(url, (0, "")))
    assert draft_mod.fetch_clinic_pages([{"url": u, "title": ""} for u in pages]) == []  # 2곳뿐 → 공통 정보 못 씀
    pages["https://clinic3.example/faq"] = (200, CONSULT * 20)
    assert len(draft_mod.fetch_clinic_pages([{"url": u, "title": ""} for u in pages])) == 3


def test_practice_facts_publish_without_clinic_links(env):
    facts = [{"id": "F1", "url": "https://www.aad.org/a", "source_title": "AAD", "kind": "downtime"},
             {"id": "F2", "url": "https://clinic1.example/en/faq", "urls": ["https://clinic1.example/en/faq"],
              "source_title": "several clinic websites", "kind": "practice"}]
    out, sources = site_mod._numbered_sources("Redness may last days [F1]. Clinics start with a consultation [F2].", facts)
    assert "clinic1.example" not in out and "[clinic websites]" in out
    assert [s["url"] for s in sources] == ["https://www.aad.org/a"]  # 출처 목록·JSON-LD 에도 병원 주소 없음
    draft = {"facts": facts, "shortform": script(fact_ids=("F1",)), "blog": blog(f"Clinics start with a consultation [F2]. Ok [F1].\n\n{DISCLOSURE}")}
    msgs, human = review_mod.check_rules(draft)
    assert not any("병원 사이트" in m.message for m in msgs) and "병원 사이트 공통 정보 포함" in human
    assert human_mod.medical_sentences(draft, lambda f: f.get("kind") == "practice") == [
        ("Clinics start with a consultation.", ["https://clinic1.example/en/faq"])]


def test_too_few_verified_facts_fails_the_draft(env):
    env.responses["write"] = write_result([{"id": "F1", "source": "S1", "quote": "not on the page at all, made up", "text": "x"}])
    with pytest.raises(llm.LLMError, match="사실이 부족"):
        make_draft(env)


def test_script_fact_ids_normalized(env):
    nested = script()
    nested["lines"] = [{**nested["lines"][0], "fact_ids": [["F1", "F2"]]},
                       {**nested["lines"][0], "fact_ids": "F3, F4"}, {**nested["lines"][0], "fact_ids": None}]
    env.responses["shortform"] = nested
    draft = common.load_draft(common.content_dir("drafts") / make_draft(env))
    assert [ln["fact_ids"] for ln in draft["shortform"]["lines"]] == [["F1", "F2"], ["F3", "F4"], []]


def test_blog_leading_title_heading_removed(env):
    draft = common.load_draft(common.content_dir("drafts") / make_draft(env))
    assert not draft["blog"]["markdown"].lstrip().startswith("#")  # 제목은 title 로 한 번만
    assert draft["blog"]["markdown"].startswith("It uses polynucleotides")


# ---- 02b 규칙 검사 ----

def rules_for(**kw):
    draft = {"facts": [{"id": "F1", "text": "x", "url": URL}], "shortform": script(**kw.get("script", {})),
             "blog": blog(kw.get("markdown"))}
    findings, human = review_mod.check_rules(draft)
    return [f.message for f in findings], human


def test_repeated_source_gap_sentences_go_to_auto_fix():
    one = f"Pain is mild [F1]. The sources we found don't give pain scores, so ask the clinic.\n\n{DISCLOSURE}"
    assert rules_for(markdown=one)[0] == []                                          # 한 번은 괜찮다
    msgs, _ = rules_for(markdown=one + "\n\n## Time\n\nThe sources don't say how long it takes. None of the sources covers bumps.")
    assert [m for m in msgs if "'출처에 없다' 문장 3번" in m]
    gap = {"check": "style", "severity": "caution", "message": "x", "quote": "y"}
    assert review_mod.fixable({"findings": [gap]}) == [gap]                           # 사람에게 보내기 전에 자동 수정으로 모은다


def test_cover_photo_needs_korea_tags_for_place_posts(env, monkeypatch, tmp_path):
    images = importlib.import_module("pipeline.site_images")
    hits = {"seoul lanterns": [{"id": 1, "tags": "lantern, hoian, vietnam", "largeImageURL": "u1"},
                               {"id": 2, "tags": "woman, seoul", "largeImageURL": "u2"}],
            "seoul city": [{"id": 3, "tags": "seoul, south korea, city", "largeImageURL": "u3"}],
            "cream jar": [{"id": 4, "tags": "tiramisu, dessert, cream", "largeImageURL": "u4"},
                          {"id": 5, "tags": "cosmetics, cream, jar", "largeImageURL": "u5"}]}
    asked = []

    def fake_get(url, timeout):
        import io, urllib.parse
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if "q" in q:
            asked.append((q["q"][0], q["orientation"][0]))
            return io.StringIO(json.dumps({"hits": hits.get(q["q"][0], [])}))
        return io.BytesIO(b"jpg")
    monkeypatch.setenv("PIXABAY_API_KEY", "k")
    monkeypatch.setattr(carousel_mod, "_get", fake_get)
    place = {"id": "a", "content_type": "procedure_travel", "shortform": {"cover_photo_query": "seoul lanterns"}}
    assert images.source_photo(place)[1]["id"] == 3                  # 호이안·사람 사진은 건너뛰고 서울 풍경으로
    assert asked == [("seoul lanterns", "horizontal"), ("seoul city", "horizontal")]
    cream = {"id": "b", "content_type": "skincare", "shortform": {"cover_photo_query": "cream jar"}}
    assert images.source_photo(cream)[1]["id"] == 5                  # 디저트 "cream" 은 화장품이 아니다


def test_clean_draft_has_no_rule_findings():
    msgs, _ = rules_for()
    assert msgs == []


@pytest.mark.parametrize("voice,expected", [
    ("The best clinic for Rejuran.", "금지 표현"),
    ("Results are guaranteed.", "금지 표현"),
    ("Visit Glow Skin Clinic in Gangnam.", "병원명"),
    ("Dr. Kim recommends it.", "의사명"),
    ("Call +82 2 123 4567.", "전화번호"),
    ("I tried it last spring.", "체험담"),
    ("Is it painful? I tried it and my skin peeled.", "체험담"),  # 질문 뒤의 체험담은 잡는다
    ("Written by a board-certified dermatologist.", "자격"),
    ("Message us at pf.kakao.com/_abc for a quote.", "예약"),
    ("See before and after photos.", "금지 표현"),
    ("Real patients' results, before and after.", "금지 표현"),
    ("The result is guaranteed, not a guess.", "금지 표현"),  # 부정어가 뒤에 있으면 그대로 차단
    ("No other way: it is the best laser option.", "금지 표현"),  # 최상급은 부정문 예외 없음
    ("Gangnam has the #1 Rejuran provider.", "금지 표현"),        # 시술 순위
    ("Which clinic is the safest?", "금지 표현"),                 # 병원 순위 (대상이 앞에)
    ("Our dermatologists explain each step.", "자격"),            # 우리 자격을 내세움
    ("This guide was medically reviewed.", "자격"),
    ("Visit Seoul Glow Dermatology today.", "병원명"),
])
def test_rule_violations_block(voice, expected):
    msgs, _ = rules_for(script={"voice": voice})
    assert any(expected in m for m in msgs), msgs


@pytest.mark.parametrize("voice", [
    "The best time to get it is winter.",
    "According to the American Academy of Dermatology, results vary.",
    "Clinics in the Apgujeong area often ask about booking early.",
    "How To Choose A Clinic in Seoul",
    "Most Korean Dermatology Clinic visits take an hour.",
    "How should I protect my skin if I go outside for a walk?",  # FAQ 독자 질문
    "Keep strict sun protection for four weeks before and after treatment.",  # 시기 표현 (전후 사진 아님)
    "Results can't be guaranteed, and lasers aren't risk-free.",  # 부정문 단서 표현
    "The fall foliage is at its best in late October.",  # 관용 표현
    "That part is best confirmed directly with your treating clinic.",  # 권고 (best + 과거분사)
    "None of this is a guarantee of a pain-free session.",  # none 부정문
    # 시술·병원 순위가 아닌 최상급, 제3자 자격 설명은 허용 (2026-11-05 운영자 결정)
    "Travelers often search for the best korean sunscreen for sensitive skin.",
    "Olive Young is one of the best places to shop for sunscreen.",
    "The survey covered 235 Korean board-certified dermatologists.",
    "Ask whether the doctor is a board-certified dermatologist.",
])
def test_allowed_phrases_pass(voice):
    msgs, _ = rules_for(script={"voice": voice})
    assert msgs == []


def test_missing_disclosures_block():
    msgs, _ = rules_for(script={"disclosure": ""}, markdown="Text [F1].")
    assert any("AI-generated" in m for m in msgs)
    assert any("AI 활용" in m for m in msgs)


def test_unsourced_numbers_and_unknown_fact_ids_block():
    msgs, _ = rules_for(script={"voice": "Downtime is 3 days.", "fact_ids": []})
    assert any("수치에 출처 없음" in m for m in msgs)
    msgs, _ = rules_for(markdown=f"Claim [F7].\n{DISCLOSURE}")
    assert any("F7" in m for m in msgs)


def test_urls_not_in_sources_block():
    msgs, _ = rules_for(markdown=f"See https://some-clinic.example/price [F1].\n{DISCLOSURE}")
    assert any("출처 목록에 없는 URL" in m for m in msgs)


def test_price_flags_human_review():
    _, human = rules_for(script={"voice": "It typically costs $300-500 in Seoul."})
    assert "가격 포함" in human


@pytest.mark.parametrize("text,flagged", [
    ("Prices run 300,000 won per session.", True),
    ("About 30만원 in Seoul.", True),
    ("Around USD 200.", True),
    ("Roughly 150 SGD.", True),
    ("| Whether the price includes VAT | Ask the clinic |", False),
    ("Ask what it costs and get the full cost in writing.", False),
    ("It won't hurt much, and 2 sessions are common.", False),
])
def test_price_needs_an_amount(text, flagged):
    from importlib import import_module
    assert bool(import_module("pipeline.02b_auto_review").PRICE.search(text)) is flagged


@pytest.mark.parametrize("url,flagged", [
    ("https://www.glowclinic.co.kr/blog/rejuran", True),
    ("https://abplasticsurgerykorea.com/ab-blog/rejuran", True),
    ("https://www.mayoclinic.org/tests-procedures/rejuran", False),  # 공신력 있는 의학 정보원
    ("https://pmc.ncbi.nlm.nih.gov/articles/PMC1/", False),
])
def test_clinic_website_sources_flagged_for_review(url, flagged):
    draft = {"facts": [{"id": "F1", "text": "x", "url": url}, {"id": "F2", "text": "y", "url": url}],
             "shortform": script(fact_ids=("F1",)), "blog": blog(f"It works [F1][F2].\n\n{DISCLOSURE}")}
    findings, _ = review_mod.check_rules(draft)
    hits = [f for f in findings if "병원 사이트" in f.message]
    assert len(hits) == (1 if flagged else 0)  # 같은 사이트는 한 건으로
    assert all(f.severity == "caution" and "F1,F2" in f.message for f in hits)


def test_auto_review_continues_after_one_draft_fails(env, monkeypatch, capsys):
    make_draft(env)
    draft_mod.create("2026-W40", 2, TOPICS["topics"][1])
    real = review_mod.review

    def flaky(path, fetch=review_mod.fetch_page):
        if path.name.startswith("2026-W40-01"):
            raise llm.LLMError("Gemini 빈 응답 (RECITATION)")
        return real(path, fetch=ok_fetch)

    monkeypatch.setattr(review_mod, "review", flaky)
    assert review_mod.main([]) == 1  # 실패는 종료 코드로 알린다
    out = capsys.readouterr().out
    assert "❗ 2026-W40-01" in out
    assert (common.content_dir("drafts") / "2026-W40-02-skin-booster-price-range" / "review.json").exists()  # 다음 초안은 검수됨


# ---- 02b 출처 검증 · 등급 ----

def test_full_review_pass(env):
    draft_id = make_draft(env)
    path = common.content_dir("drafts") / draft_id
    result = review_mod.review(path, fetch=ok_fetch)
    assert result["grade"] == "pass", result["findings"]
    assert "새 유형 첫 게시물(procedure)" in result["always_human"]
    assert (path / "review.json").exists()


@pytest.mark.parametrize("fetch,verdict,grade", [
    (lambda u: (404, ""), "supported", "block"),
    (lambda u: (0, ""), "supported", "block"),
    (lambda u: (403, ""), "supported", "caution"),
    (ok_fetch, "unsupported", "block"),
    (ok_fetch, "weak", "caution"),
])
def test_source_verification_grades(env, fetch, verdict, grade):
    draft_id = make_draft(env)
    env.responses["source_check"] = {"results": [{"id": "F1", "verdict": verdict}]}
    result = review_mod.review(common.content_dir("drafts") / draft_id, fetch=fetch)
    assert result["grade"] == grade


def test_cross_review_findings_are_caution(env):
    draft_id = make_draft(env)
    env.responses["cross_review"] = {"findings": [{"severity": "minor", "where": "blog", "quote": "q",
                                                   "issue": "soften", "suggestion": "s"}]}
    result = review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
    assert result["grade"] == "caution"
    assert "⚠️" in review_mod.summary_line(result)
    cross = next(p for s, p in env.calls if s == "cross_review")
    assert f'quote: "{QUOTE}"' in cross  # 원문 인용까지 봐야 원문 그대로 쓴 문장을 '더 말한다'로 잡지 않는다


# ---- 03 사람 검수 ----

def test_parse_reply_formats():
    cmds = human_mod.parse_reply("1,3,4 승인\n2 수정: 가격 출처 다시\n5 폐기")
    assert [(c.action, c.numbers) for c in cmds] == [("approve", [1, 3, 4]), ("revise", [2]), ("reject", [5])]
    assert cmds[1].note == "가격 출처 다시"
    assert human_mod.parse_reply("전체 승인")[0].numbers == []
    assert human_mod.parse_reply("1~3 승인")[0].numbers == [1, 2, 3]
    assert human_mod.parse_reply("게시 OK")[0].action == "publish_ok"
    assert human_mod.parse_reply("2번 자막 수정: 더 크게")[0].note == "더 크게"
    with pytest.raises(human_mod.ReplyError):
        human_mod.parse_reply("좋아 보이네")


def _two_reviewed_drafts(env):
    make_draft(env)
    second = draft_mod.create("2026-W40", 2, TOPICS["topics"][1])
    first_path = common.content_dir("drafts") / "2026-W40-01-what-is-rejuran"
    review_mod.review(first_path, fetch=ok_fetch)
    env.responses["cross_review"] = {"findings": [{"severity": "minor", "issue": "x"}]}
    review_mod.review(common.content_dir("drafts") / second, fetch=ok_fetch)
    return "2026-W40-01-what-is-rejuran", second


def test_list_and_approve_moves_files_and_logs_agreement(env, tmp_path):
    first, second = _two_reviewed_drafts(env)
    msg = human_mod.list_message("drafts")
    assert "1. [W40-01] What is Rejuran?" in msg and "✅" in msg and "⚠️" in msg
    out = human_mod.apply("1 승인\n2 폐기")
    assert (common.content_dir("approved") / first / "draft.json").exists()
    assert (common.content_dir("rejected") / second / "history.json").exists()
    rows = (tmp_path / "logs" / "review_agreement.csv").read_text(encoding="utf-8").splitlines()
    assert rows[1].endswith("pass,approve,1") and rows[2].endswith("caution,reject,1")
    assert len(out) == 2


def test_approve_all_holds_caution_without_confirm(env):
    first, second = _two_reviewed_drafts(env)
    human_mod.list_message("drafts")
    out = human_mod.apply("전체 승인")
    assert (common.content_dir("approved") / first).exists()
    assert (common.content_dir("drafts") / second).exists()
    assert any("번호로 골라 승인" in line for line in out)
    human_mod.apply("전체 승인", confirm=True)
    assert (common.content_dir("approved") / second).exists()


def test_review_message_readable_on_phone(env):
    first, second = _two_reviewed_drafts(env)
    msg = human_mod.list_message("drafts")
    assert "🎬 대본:" in msg and "· Rejuran uses polynucleotides." in msg  # 대본 전문
    assert "⚠️ [?/minor] x" in msg  # 걸린 항목을 메시지에서 바로
    # 2026-12-10 운영자 요청: 전문은 첨부로 가므로 제목·구성 요약은 메시지에 넣지 않는다
    assert "📝 블로그:" not in msg and "What it is" not in msg
    assert "script.md" not in msg  # PC 경로 대신 첨부
    media = re.findall(r"^MEDIA:`(.+)`$", msg, re.M)
    assert len(media) == 2 and all(Path(m).exists() for m in media)
    doc = Path(media[1]).read_text(encoding="utf-8")
    assert doc.startswith(f"# [W40-02] {second}") and "## 검수에서 걸린 항목" in doc and "## 블로그" in doc
    assert f"> {QUOTE}" not in doc and URL not in doc  # 2026-11-26: 링크 주석 없이 글만


def test_approved_draft_can_be_withdrawn_before_publishing(env):
    first, second = _two_reviewed_drafts(env)
    human_mod.list_message("drafts")
    human_mod.apply("전체 승인", confirm=True)
    msg = human_mod.list_message("approved")
    assert msg.startswith("[승인됨 2건") and "1. [W40-01] What is Rejuran?" in msg
    with pytest.raises(human_mod.ReplyError):
        human_mod.apply("1 승인", stage="approved")  # 승인됨 단계에서는 철회(폐기)만
    out = human_mod.apply("2 폐기", stage="approved")
    assert "rejected" in out[0] and (common.content_dir("rejected") / second / "draft.json").exists()
    assert (common.content_dir("approved") / first).exists()
    rows = (common.log_dir() / "review_agreement.csv").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 3  # 헤더 + 승인 2건 — 철회는 자동/사람 일치 기록에 넣지 않는다


def test_invalid_reply_moves_nothing(env):
    first, _ = _two_reviewed_drafts(env)
    human_mod.list_message("drafts")
    with pytest.raises(human_mod.ReplyError):
        human_mod.apply("1 승인\n9 폐기")  # 9번 없음 → 1번도 처리하지 않는다
    assert (common.content_dir("drafts") / first).exists()


def test_revise_reply_enqueues_worker_request(env):
    first, _ = _two_reviewed_drafts(env)
    human_mod.list_message("drafts")
    out = human_mod.apply("1 수정: 톤 부드럽게")
    reqs = list((common.content_dir() / "requests").glob("*.json"))
    assert len(reqs) == 1 and "접수" in out[0]
    req = common.load_json(reqs[0])
    assert req == {**req, "kind": "revise", "draft_id": first, "note": "톤 부드럽게"}


def test_publish_ok_only_from_rendered(env):
    first, _ = _two_reviewed_drafts(env)
    human_mod.list_message("drafts")
    with pytest.raises(human_mod.ReplyError):
        human_mod.apply("게시 OK")  # drafts 단계에서는 불가
    human_mod.apply("1 승인")
    # 04 렌더링 단계 대신 직접 rendered 로 옮겨 게시 전 확인을 시험
    (common.content_dir("rendered")).mkdir(parents=True)
    (common.content_dir("approved") / first).rename(common.content_dir("rendered") / first)
    human_mod.list_message("rendered")
    human_mod.apply("게시 OK", stage="rendered")
    assert (common.content_dir("ready_to_publish") / first / "draft.json").exists()


def test_disallowed_moves_rejected(env):
    with pytest.raises(ValueError):
        human_mod.move("x", "drafts", "ready_to_publish")
    with pytest.raises(ValueError):
        human_mod.move("x", "approved", "published")


def test_visual_directions_are_checked():
    draft = {"facts": [{"id": "F1", "text": "x", "url": URL}], "shortform": script(), "blog": blog()}
    draft["shortform"]["lines"][0]["visual"] = "split-screen before and after of a patient"
    findings, _ = review_mod.check_rules(draft)
    assert any("before and after" in f.message for f in findings)


# ---- 02c Claude Code 외부 검수 ----

external_mod = importlib.import_module("pipeline.02c_external_review")


@pytest.fixture
def external(env, monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "stage_config", _external_stage_config)  # 검수 단계 = claude_code
    monkeypatch.setattr(external_mod, "queue_dir", lambda kind: tmp_path / "review-queue" / kind)
    return env


def _pending_draft(external):
    draft_id = make_draft(external)
    path = common.content_dir("drafts") / draft_id
    result = review_mod.review(path, fetch=ok_fetch)
    return draft_id, path, result


def test_external_mode_marks_pending_without_api_calls(external):
    _, path, result = _pending_draft(external)
    assert result["grade"] == "pending"
    assert not any(stage in ("source_check", "cross_review") for stage, _ in external.calls)
    assert result["sources"][0]["page_excerpt"].startswith("Polynucleotide")
    assert "⏳" in review_mod.summary_line(result)


def test_rule_block_outranks_pending(external):
    external.responses["shortform"] = script(voice="The best clinic for Rejuran.")
    _, _, result = _pending_draft(external)
    assert result["grade"] == "block"


def test_export_packet_and_no_duplicate_export(external):
    draft_id, path, _ = _pending_draft(external)
    packet_path = external_mod.export()
    packet = common.load_json(packet_path)
    entry = packet["drafts"][0]
    assert entry["draft_id"] == draft_id and entry["sources"][0]["fact_ids"] == ["F1"]
    assert "page_excerpt" in entry["sources"][0] and entry["needs_cross_review"]
    assert "NON-NEGOTIABLE CONTENT RULES" in packet["instructions"] and packet["packet_id"] in packet["instructions"]
    assert external_mod.export() is None  # 이미 요청한 초안은 다시 내보내지 않는다
    packet_path.unlink()  # claude -p 실패 시 스크립트가 요청 파일을 버린다
    assert external_mod.export() is not None  # → 다음 실행 때 재요청


def _result(packet, verdict="supported", findings=()):
    entry = packet["drafts"][0]
    return {"packet_id": packet["packet_id"], "reviewer": "claude-code", "drafts": [{
        "draft_id": entry["draft_id"], "draft_hash": entry["draft_hash"],
        "sources": [{"id": "F1", "verdict": verdict, "evidence": "..."}],
        "findings": list(findings), "overall": "ok"}]}


@pytest.mark.parametrize("verdict,findings,grade", [
    ("supported", [], "pass"),
    ("weak", [], "caution"),
    ("unsupported", [], "block"),
    ("supported", [{"severity": "minor", "where": "blog", "quote": "q", "issue": "soften", "suggestion": "s"}], "caution"),
])
def test_import_regrades(external, tmp_path, verdict, findings, grade):
    _, path, _ = _pending_draft(external)
    packet = common.load_json(external_mod.export())
    result_path = tmp_path / "r.result.json"
    common.save_json(result_path, _result(packet, verdict, findings))
    lines = external_mod.import_result(result_path)
    review = common.load_review(path)
    assert review["grade"] == grade and len(lines) == 1
    assert review["cross_review"]["model"] == "claude-code"
    assert "page_excerpt" not in review["sources"][0]
    assert not any(f["severity"] == "pending" for f in review["findings"])
    assert external_mod.import_result(result_path) == []  # 두 번 반영해도 무해
    assert not list((tmp_path / "review-queue" / "pending").glob("*.json"))  # 반영 후 요청 파일 삭제


def test_import_skips_drafts_changed_after_export(external, tmp_path):
    draft_id, path, _ = _pending_draft(external)
    packet = common.load_json(external_mod.export())
    draft_mod.revise(draft_id, "tone")
    review_mod.review(path, fetch=ok_fetch)
    result_path = tmp_path / "r.result.json"
    common.save_json(result_path, _result(packet))
    assert external_mod.import_result(result_path) == []
    assert common.load_review(path)["grade"] == "pending"
    assert external_mod.export() is not None  # 바뀐 초안은 다시 요청


def test_missing_verdict_needs_human(external, tmp_path):
    _, path, _ = _pending_draft(external)
    packet = common.load_json(external_mod.export())
    result = _result(packet)
    result["drafts"][0]["sources"] = []
    common.save_json(tmp_path / "r.json", result)
    external_mod.import_result(tmp_path / "r.json")
    assert common.load_review(path)["grade"] == "caution"


def test_pending_drafts_are_not_approved_without_confirm(external):
    draft_id, _, _ = _pending_draft(external)
    human_mod.list_message("drafts")
    out = human_mod.apply("1 승인")
    assert "검수 대기" in out[0]
    assert (common.content_dir("drafts") / draft_id).exists()


# ---- worker (Hermes 크론) ----

worker_mod = importlib.import_module("pipeline.worker")


def fake_claude(verdict="supported"):
    """claude -p 대신: 요청 파일을 읽어 결과 파일을 쓴다."""
    def runner(packet_path):
        packet = common.load_json(packet_path)
        result = {"packet_id": packet["packet_id"], "reviewer": "claude-code", "drafts": [
            {"draft_id": d["draft_id"], "draft_hash": d["draft_hash"],
             "sources": [{"id": fid, "verdict": verdict} for s in d["sources"] for fid in s["fact_ids"]],
             "findings": [], "overall": "ok"} for d in packet["drafts"]]}
        out = packet_path.parent.parent / "done" / f"{packet['packet_id']}.result.json"
        common.save_json(out, result)
        return out
    return runner


@pytest.fixture
def worker_env(external, monkeypatch):
    monkeypatch.setattr(review_mod, "fetch_page", ok_fetch)
    monkeypatch.setattr(review_mod.review_with_regeneration, "__defaults__", (ok_fetch,))
    common.save_json(common.content_dir("topics") / "2026-W40.json", TOPICS)
    return external


def test_request_drafts_validates_and_enqueues(worker_env):
    msg = worker_mod.request_drafts("1, 2")
    assert "2026-W40" in msg and "What is Rejuran?" in msg
    assert len(list(worker_mod.requests_dir().glob("*.json"))) == 1
    with pytest.raises(ValueError):
        worker_mod.request_drafts("9")


def test_worker_full_cycle_then_silent(worker_env):
    worker_mod.request_drafts("1")
    message, failures = worker_mod.run(review_runner=fake_claude())
    assert failures == []
    assert "1. [W40-01] What is Rejuran?" in message and "✅" in message
    assert not list(worker_mod.requests_dir().glob("*.json"))
    message, failures = worker_mod.run(review_runner=fake_claude())
    assert message == "" and failures == []  # 할 일 없으면 조용한 틱


def test_worker_claude_failure_reported_and_retried(worker_env):
    worker_mod.request_drafts("1")

    def broken(packet_path):
        packet_path.unlink()
        raise external_mod.ClaudeReviewError("no result")

    message, failures = worker_mod.run(review_runner=broken)
    assert failures and "⏳" in message and "Claude Code 검수 실패" in message
    message, failures = worker_mod.run(review_runner=fake_claude())
    assert failures == [] and "✅" in message  # 다음 틱에 재요청돼 반영


def test_worker_failed_request_is_quarantined(worker_env):
    worker_mod.enqueue("revise", draft_id="nope", note="x")
    message, failures = worker_mod.run(review_runner=fake_claude())
    assert failures and (worker_mod.requests_dir() / "failed").exists()
    assert not list(worker_mod.requests_dir().glob("*.json"))


def test_caution_findings_are_fixed_once_before_human_review(env):
    env.responses["cross_review"] = {"findings": [
        {"severity": "major", "where": "blog", "quote": "It uses polynucleotides", "issue": "adds a detail", "suggestion": "cut"}],
        "overall": "x"}
    path = common.content_dir("drafts") / make_draft(env)
    env.responses["write"] = {"shortform": script(), "blog": blog(f"It is a polynucleotide injection [F1]. Results vary; ask a licensed doctor.\n\n{DISCLOSURE}")}
    result = review_mod.review_with_regeneration(path, fetch=ok_fetch)
    fixes = [p for stage, p in env.calls if stage == "write" and "REVIEW FINDINGS" in p]
    assert len(fixes) == 1  # ⚠️ 지적 → 자동 수정 1회만 (고친 뒤에도 남으면 사람에게)
    assert "adds a detail" in fixes[0] and "quoted: It uses polynucleotides" in fixes[0]
    draft = common.load_draft(path)
    assert draft["autofixed"] == 1 and draft["revisions"][-1]["kind"] == "fix"
    fixed = draft["revisions"][-1]  # 무엇을 왜 고쳤는지 기록
    assert fixed["findings"][0]["quote"] == "It uses polynucleotides" and "adds a detail" in fixed["findings"][0]["why"]
    assert fixed["changes"] == [{"before": "It uses polynucleotides [F1]. Results vary; ask a licensed doctor.",
                                 "after": "It is a polynucleotide injection [F1]. Results vary; ask a licensed doctor."}]
    assert result["grade"] == "caution" and common.load_review(path) == result  # 고친 버전으로 다시 검수
    human_mod.list_message("drafts")
    assert "🛠 검수 지적 1건 자동 수정" in human_mod.draft_messages("drafts")[0]
    review_mod.review_with_regeneration(path, fetch=ok_fetch)  # 같은 버전은 다시 고치지 않는다
    assert len([p for stage, p in env.calls if stage == "write" and "REVIEW FINDINGS" in p]) == 1


def test_unfixable_cautions_go_straight_to_human(env):
    path = common.content_dir("drafts") / make_draft(env)
    review_mod.review_with_regeneration(path, fetch=lambda u: (403, ""))  # 봇 차단 출처 → 문장으로 못 고친다
    assert common.load_review(path)["grade"] == "caution"
    assert not any(stage == "write" and "REVIEW FINDINGS" in p for stage, p in env.calls)


def test_worker_sends_each_draft_then_summary(worker_env):
    worker_mod.request_drafts("1, 2")
    sent = []
    message, failures = worker_mod.run(review_runner=fake_claude(), sender=lambda text: sent.append(text) or True)
    assert not failures and len(sent) == 2
    assert sent[0].startswith("[초안 1/2 · 글번호 W40-01]") and "🎬 숏폼 대본" in sent[0] and "📝 블로그: Rejuran explained" in sent[0]
    # 남은 지적 → 의료 문장과 출처 → 대본 순, 블로그 전문은 요청할 때만
    assert sent[0].index("🔎 남은 지적") < sent[0].index("🩺 의료 정보 확인") < sent[0].index("🎬 숏폼 대본")
    assert "• It uses polynucleotides." in sent[0] and "• (대본) Rejuran uses polynucleotides." in sent[0] and f"↳ {URL}" not in sent[0]
    assert "Results vary; ask a licensed doctor." not in sent[0] and "`1번 블로그 보여줘`" in sent[0]
    assert "↑ 초안 전문은 위 메시지에" in message and "MEDIA:" not in message and "🎬" not in message  # 요약만
    assert "1. [W40-01] What is Rejuran?" in message


def test_medical_sentences_list_only_medical_citations(monkeypatch):
    monkeypatch.setattr(human_mod, "shortform_on", lambda: True)  # 대본 줄도 포함되는 경우
    draft = {"facts": [{"id": "F1", "url": "https://www.aad.org/a", "kind": "downtime"},
                       {"id": "F2", "url": "https://english.visitkorea.or.kr/x", "kind": "travel"}],
             "blog": {"markdown": "## Recovery\n\n- **Redness** may last 1-3 days [F1]. The palace opens at 9:00 [F2]. "
                                  "Ask your clinic.\n\nBoth [F1][F2] apply."},
             "shortform": {"lines": [{"voice": "Redness may last days.", "fact_ids": ["F1"]},
                                     {"voice": "Palace opens at nine.", "fact_ids": ["F2"]}]}}
    assert human_mod.medical_sentences(draft) == [
        ("Redness may last 1-3 days.", ["https://www.aad.org/a"]),  # 마크다운 기호·[F#] 제거
        ("Both apply.", ["https://www.aad.org/a"]),                    # 여행 출처는 빼고 의료 출처만
        ("(대본) Redness may last days.", ["https://www.aad.org/a"])]


def test_worker_falls_back_to_attachments_when_send_fails(worker_env):
    worker_mod.request_drafts("1")
    message, _ = worker_mod.run(review_runner=fake_claude(), sender=lambda text: False)
    assert "MEDIA:" in message and "🎬 대본:" in message


def test_worker_keeps_request_when_writer_is_rate_limited(worker_env):
    worker_mod.request_drafts("1")
    real = worker_env.__class__.__call__

    def limited(self, stage, cfg, system, prompt):
        if stage.startswith("write"):
            raise llm.RateLimited("Claude 사용량 한도: usage limit reached")
        return real(self, stage, cfg, system, prompt)

    llm.set_backend(limited.__get__(worker_env))
    message, failures = worker_mod.run(review_runner=fake_claude())
    assert not failures and "⏳ Claude 사용량 한도" in message  # 실패가 아니다 — 대기 안내 한 번
    assert len(list(worker_mod.requests_dir().glob("*.json"))) == 1  # 버리지 않고 나중에 재시도
    assert not (worker_mod.requests_dir() / "failed").exists()
    assert worker_mod.claude_hold() is not None
    assert worker_mod.run(review_runner=fake_claude()) == ("", [])  # 대기 중에는 조용히 건너뛴다 (알림·비용 없음)
    llm.set_backend(worker_env)
    worker_mod.hold_file().unlink()  # 초기화 시각이 지났다고 치고
    message, failures = worker_mod.run(review_runner=fake_claude())
    assert not failures and not list(worker_mod.requests_dir().glob("*.json"))
    assert not worker_mod.hold_file().exists()


@pytest.mark.parametrize("error,now,until", [
    ("You've hit your session limit · resets 11:30am (Asia/Seoul)", "2026-10-06T09:44", "2026-10-06T11:32"),
    ("usage limit · resets 1pm", "2026-10-06T22:10", "2026-10-07T13:02"),   # 이미 지났으면 다음 날
    ("Claude AI usage limit reached", "2026-10-06T09:44", "2026-10-06T10:16"),  # 시각을 못 읽으면 30분
])
def test_claude_hold_until_reset_time(worker_env, error, now, until):
    from datetime import datetime as dt
    assert worker_mod.set_hold(error, dt.fromisoformat(now)) == dt.fromisoformat(until)
    assert worker_mod.claude_hold(dt.fromisoformat(now)) == dt.fromisoformat(until)
    assert worker_mod.claude_hold(dt.fromisoformat(until)) is None


@pytest.mark.parametrize("stdout,code,expect", [
    (json.dumps({"is_error": False, "result": '{"ok": true}',  # 보조 작업용 Haiku 가 먼저 나와도 실제 작성 모델을 기록
                 "modelUsage": {"claude-haiku-4-5": {"outputTokens": 40}, "claude-sonnet-5": {"outputTokens": 5000}}}), 0, "ok"),
    (json.dumps({"is_error": True, "result": "Claude AI usage limit reached|1759712400"}), 1, llm.RateLimited),
    (json.dumps({"is_error": True, "result": "Invalid model name"}), 1, llm.LLMError),
    (json.dumps({"is_error": True, "result": "Fable 5.2 requires usage credits. Switch to another model, or manage usage credits"}),
     1, "model"),
    ("not json", 1, llm.LLMError),
])
def test_claude_cli_provider(monkeypatch, stdout, code, expect):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr="")

    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    cfg = {"provider": "claude_cli", "tools": ["WebSearch", "WebFetch"], "model": "opus"}
    if expect == "model":  # 한도가 아니라 설정 문제 — 기다리지 않고 바꿀 곳을 알린다
        with pytest.raises(llm.LLMError, match="claude_cli_model") as e:
            llm._claude_cli("write", cfg, None, "PROMPT")
        assert not isinstance(e.value, llm.RateLimited)
        return
    if expect == "ok":
        r = llm._claude_cli("write", cfg, None, "PROMPT")
        assert r.text == '{"ok": true}' and r.model == "claude-sonnet-5"
        assert seen["input"] == "PROMPT" and "WebSearch,WebFetch" in seen["cmd"]
        assert seen["cmd"][seen["cmd"].index("--model") + 1] == "opus"
        assert "skin-claude-" in seen["cwd"]  # 저장소 밖에서 실행 (CLAUDE.md 를 읽지 않게)
    else:
        with pytest.raises(expect):
            llm._claude_cli("write", cfg, None, "PROMPT")


def test_worker_lock_is_exclusive(tmp_path):
    path = tmp_path / ".lock"
    with path.open("w") as first:
        assert worker_mod.try_lock(first)
        with path.open("w") as second:
            assert not worker_mod.try_lock(second)  # 이전 실행이 잡고 있으면 건너뜀
    with path.open("w") as again:
        assert worker_mod.try_lock(again)  # 닫으면 풀린다


def test_worker_revise_request_regenerates(worker_env):
    worker_mod.request_drafts("1")
    worker_mod.run(review_runner=fake_claude())
    human_mod.apply("1 수정: 톤 부드럽게")
    message, failures = worker_mod.run(review_runner=fake_claude())
    draft = common.load_draft(common.content_dir("drafts") / "2026-W40-01-what-is-rejuran")
    assert failures == [] and draft["revisions"][-1]["note"] == "톤 부드럽게" and "✅" in message


# ---- 스폰서 트랙 ----

sponsors_mod = importlib.import_module("pipeline.sponsors")
from datetime import date, datetime, timedelta, timezone  # noqa: E402

SPONSOR = {"id": "glow", "name_en": "Glow Skin Clinic", "name_ko": "글로우피부과의원",
           "official_url": "https://www.glow-clinic.example",
           "contract": {"type": "monthly", "start": "2026-01-01", "end": "2099-12-31"},
           "ad_review_required": False, "review_no": ""}


def write_sponsors(tmp_path, *items):
    import yaml
    (tmp_path / "sponsors.yaml").write_text(yaml.safe_dump({"sponsors": list(items)}, allow_unicode=True), encoding="utf-8")


@pytest.fixture
def sponsored(env, tmp_path):
    write_sponsors(tmp_path, SPONSOR)
    env.responses["blog"] = blog(f"# Rejuran at Glow Skin Clinic\n\nGlow Skin Clinic offers Rejuran [F1]. "
                                 f"See https://www.glow-clinic.example/rejuran. Results vary; consult a doctor.")
    return env


def make_sponsored(env):
    return draft_mod.create_sponsored("glow", "Rejuran at Glow Skin Clinic", "what to expect")


@pytest.mark.parametrize("change,error", [
    ({"contract": {"type": "per_patient", "start": "2026-01-01", "end": "2026-12-31"}}, "monthly"),
    ({"official_url": "http://glow.example"}, "https"),
    ({"id": "Glow Clinic"}, "id"),
])
def test_sponsor_validation(change, error):
    with pytest.raises(sponsors_mod.SponsorError, match=error):
        sponsors_mod.validate({**SPONSOR, **change})


def test_sponsored_draft_has_disclosures_and_sponsor_rules(sponsored):
    draft_id = make_sponsored(sponsored)
    draft = common.load_draft(common.content_dir("drafts") / draft_id)
    assert draft_id.startswith("sp-glow-") and draft["content_type"] == "sponsored"
    assert draft["shortform"]["on_screen_disclosure"].startswith("Sponsored by Glow Skin Clinic")
    assert draft["blog"]["markdown"].startswith("> **Sponsored content — this is an advertisement by Glow Skin Clinic.**")
    research_prompt = sponsored.calls[0][1]
    assert "labeled advertisement" in research_prompt and "NON-NEGOTIABLE CONTENT RULES" not in research_prompt


def test_sponsored_rules_allow_own_clinic_only(sponsored):
    draft = common.load_draft(common.content_dir("drafts") / make_sponsored(sponsored))
    findings, human = review_mod.check_rules(draft)
    assert [f.message for f in findings] == []
    assert any("병원 확인 필요" in h for h in human)
    draft["blog"]["markdown"] += " Unlike Shine Dermatology, call 02-123-4567."
    msgs = [f.message for f in review_mod.check_rules(draft)[0]]
    assert any("병원명" in m for m in msgs) and any("전화번호" in m for m in msgs)


def test_sponsored_missing_disclosure_or_expired_contract_blocks(sponsored, tmp_path):
    draft = common.load_draft(common.content_dir("drafts") / make_sponsored(sponsored))
    draft["blog"]["markdown"] = draft["blog"]["markdown"].split("\n\n", 1)[1]
    draft["shortform"]["on_screen_disclosure"] = "AI-generated content"
    msgs = [f.message for f in review_mod.check_rules(draft)[0]]
    assert any("[blog] 스폰서 광고 표시 없음" in m for m in msgs) and any("[script] 영상 내 스폰서" in m for m in msgs)
    expired = {**SPONSOR, "contract": {"type": "monthly", "start": "2020-01-01", "end": "2020-12-31"},
               "ad_review_required": True}
    draft["sponsor"] = sponsors_mod.validate(expired)
    msgs = [f.message for f in review_mod.check_rules(draft)[0]]
    assert any("계약 기간 아님" in m for m in msgs) and any("심의번호 없음" in m for m in msgs)


def test_expired_sponsor_cannot_start_draft(env, tmp_path):
    write_sponsors(tmp_path, {**SPONSOR, "contract": {"type": "per_post", "start": "2020-01-01", "end": "2020-02-01"}})
    with pytest.raises(sponsors_mod.SponsorError):
        make_sponsored(env)
    with pytest.raises(ValueError):
        worker_mod.request_sponsored("glow", "t", "a")


def test_neutral_draft_mentioning_sponsor_is_blocked(env, tmp_path):
    write_sponsors(tmp_path, SPONSOR)
    msgs, _ = rules_for(script={"voice": "Many visitors go to glow-clinic.example for this."})
    assert any("중립 글에 스폰서 병원 노출" in m for m in msgs)


def test_travel_candidates_split_events_and_general(env, monkeypatch):
    # 2026-12-24: 시술 × 여행 주 2편 = 행사 1 + 일반 1 — 후보 4개 중 행사 2 + 일반 2, 한쪽이 모자라면 다른 쪽으로
    ev = {"name": "Rink", "start": "2026-12-01", "end": "2027-01-31", "source": "https://visitseoul.net/r"}
    topic = lambda i, title, **kw: {"id": f"bank-{i}", "axis": "procedure_travel", "title": title, "angle": "a",
                                    "why_now": "w", "checked": True, **kw}
    events = [topic(f"e{i}", f"Event {i} after Botox", event=ev, wave=1) for i in range(3)]
    general = [topic(f"g{i}", f"Trip {i} after a laser") for i in range(3)]
    others = [{**topic(f"{a}{i}", f"{a} topic {i}"), "axis": a} for a in ("procedure", "how_to", "skincare") for i in range(2)]
    monkeypatch.setattr(topics_mod, "seed_topics", lambda: events + general + others)
    travel = lambda: [t for t in topics_mod.from_seed("2026-W50", 10)["topics"] if t["axis"] == "procedure_travel"]
    kinds = Counter(bool(t.get("event")) for t in travel())
    assert kinds == {True: 2, False: 2}                                          # 행사가 점수로 앞서도 2개까지만
    topics = topics_mod.by_day(topics_mod.from_seed("2026-W50", 10)["topics"])
    msg = topics_mod.telegram_message("2026-W50", topics)
    assert "중 2개 — 🗓 행사 1 + 일반 1" in msg
    example = [int(n) for n in msg.split("(예: ")[1].split(")")[0].split(",")]
    trip = [topics[n - 1] for n in example if topics[n - 1]["axis"] == "procedure_travel"]
    assert sorted(bool(t.get("event")) for t in trip) == [False, True]           # 예시도 행사 1 + 일반 1
    monkeypatch.setattr(topics_mod, "seed_topics", lambda: events[:1] + general + others)
    assert Counter(bool(t.get("event")) for t in travel()) == {True: 1, False: 3}  # 행사가 모자라면 일반으로 채운다


def test_neutral_draft_mentioning_related_business_is_blocked(env, tmp_path):
    import yaml
    (tmp_path / "sponsors.yaml").write_text(yaml.safe_dump(
        {"related": [{"name_en": "Dew Form", "official_url": "https://www.dewform.example"}]}), encoding="utf-8")
    msgs, _ = rules_for(script={"voice": "Dew formation on the skin is normal."})
    assert not any("관련 업체" in m for m in msgs)  # 다른 낱말 속은 안 걸린다
    msgs, _ = rules_for(script={"voice": "Many visitors buy Dew Form sunscreen."})
    assert any("중립 글에 관련 업체 노출" in m for m in msgs)
    draft = {"facts": [{"id": "F1", "text": "x", "url": "https://global.oliveyoung.com/product/detail?prdtNo=GA220012345",
                        "source_title": "DEW FORM Sun Cream | OLIVE YOUNG Global"}], "shortform": script(), "blog": blog(None)}
    assert any("[products] 중립 글에 관련 업체 노출" in f.message for f in review_mod.check_rules(draft)[0])


def test_sponsored_approval_requires_current_clinic_confirmation(sponsored):
    draft_id = make_sponsored(sponsored)
    path = common.content_dir("drafts") / draft_id
    review_mod.review(path, fetch=ok_fetch)
    msg = human_mod.list_message("drafts")
    assert "💼글로우피부과의원 광고 · 병원확인 대기" in msg
    out = human_mod.apply("1 승인", confirm=True)
    assert "병원 확인 전" in out[0] and path.exists()  # --confirm 으로도 우회 불가
    human_mod.apply("1 병원확인")
    draft_mod.revise(draft_id, "tone")  # 내용이 바뀌면 병원 확인 무효
    assert "병원 확인 전" in human_mod.apply("1 승인", confirm=True)[0]
    human_mod.apply("1 병원확인")
    common.save_json(path / "review.json", {"grade": "block", "findings": []})
    assert "스폰서 글 자동검수 차단" in human_mod.apply("1 승인")[0] and path.exists()   # 스폰서 ⛔ 만 재확인 (2026-11-05)
    human_mod.apply("1 승인", confirm=True)
    assert (common.content_dir("approved") / draft_id / "sponsor_approval.json").exists()


def test_sponsor_ok_on_neutral_draft_is_noop(env):
    make_draft(env)
    human_mod.list_message("drafts")
    assert "스폰서 글이 아닙니다" in human_mod.apply("1 병원확인")[0]


def test_worker_processes_sponsored_request(sponsored, monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "stage_config", _external_stage_config)
    monkeypatch.setattr(external_mod, "queue_dir", lambda kind: tmp_path / "review-queue" / kind)
    monkeypatch.setattr(review_mod.review_with_regeneration, "__defaults__", (ok_fetch,))
    assert "요청 접수" in worker_mod.request_sponsored("glow", "Rejuran at Glow Skin Clinic", "what to expect")
    captured = {}

    def runner(packet_path):
        captured["packet"] = common.load_json(packet_path)
        return fake_claude()(packet_path)

    message, failures = worker_mod.run(review_runner=runner)
    assert failures == [] and "💼글로우피부과의원" in message
    assert captured["packet"]["drafts"][0]["sponsor"]["name_en"] == "Glow Skin Clinic"
    assert "Sponsored drafts" in captured["packet"]["instructions"]


# ---- 링크 유입 추적 (tracker) ----

tracker_mod = importlib.import_module("pipeline.tracker")

STATS = {"from": "2026-10-01", "to": "2026-10-31", "sponsor": "glow",
         "totals": {"clicks": 40, "unique_daily": 31, "bots": 5},
         "by_source": [{"source": "tiktok", "clicks": 25}, {"source": "ai", "clicks": 10}, {"source": "direct", "clicks": 5}],
         "by_link": [{"code": "abc234", "label": "Rejuran guide", "sponsor_id": "glow", "clicks": 40}],
         "by_day": [{"day": "2026-10-02", "clicks": 40}], "by_country": [{"country": "US", "clicks": 30}, {"country": "TH", "clicks": 10}]}


def test_tracker_add_link_only_to_sponsor_site(env, tmp_path, monkeypatch):
    write_sponsors(tmp_path, SPONSOR)
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    sent = {}
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None: sent.update(body=body) or
                        {"code": "abc234", "url": "https://go.example/abc234"})
    tracker_mod.add_link("glow", None, "Rejuran guide")
    assert sent["body"]["target_url"] == "https://www.glow-clinic.example"
    tracker_mod.add_link("glow", "https://book.glow-clinic.example/rejuran", "sub")  # 하위 도메인 허용
    with pytest.raises(tracker_mod.TrackerError):
        tracker_mod.add_link("glow", "https://glow-clinic.example.evil.com/", "spoof")


def test_tracker_weekly_message_and_silence():
    msg = tracker_mod.weekly_message(STATS, {"totals": {"clicks": 30}})
    assert "클릭 40" in msg and "지난주 대비 +10" in msg and "AI 검색 답변에서 넘어온 클릭 10건" in msg
    empty = {**STATS, "totals": {"clicks": 0, "unique_daily": 0, "bots": 0}, "by_source": [], "by_link": []}
    assert tracker_mod.weekly_message(empty, {"totals": {"clicks": 0}}) == ""


def test_tracker_sponsor_report_content():
    report = tracker_mod.sponsor_report(sponsors_mod.validate(SPONSOR), "2026-10", STATS)
    assert "글로우피부과의원" in report and "**40**" in report
    assert "| TikTok | 25 | 62% |" in report and "| AI 검색 답변 | 10 | 25% |" in report
    assert "utm_source" in report and "정액" in report


def test_tracker_report_silent_when_unconfigured(monkeypatch, capsys):
    monkeypatch.delenv("TRACKER_URL", raising=False)
    assert tracker_mod.main(["report"]) == 0
    assert capsys.readouterr().out == ""


def test_sponsored_draft_records_platform_policy(sponsored):
    draft_id = make_sponsored(sponsored)
    draft = common.load_draft(common.content_dir("drafts") / draft_id)
    assert "tiktok" in draft["platforms"]["blocked"] and "tiktok" not in draft["platforms"]["allowed"]
    assert "blog" in draft["platforms"]["allowed"]
    assert any("18" in r for r in draft["platforms"]["requires"]["instagram"])
    review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
    assert re.search(r"tiktok(, \w+)* 게시 불가", human_mod.list_message("drafts"))


def test_tracker_sponsor_link_is_blog_only(env, tmp_path, monkeypatch, capsys):
    write_sponsors(tmp_path, SPONSOR)
    monkeypatch.setattr(tracker_mod, "_request", lambda *a, **k: {"code": "abc234", "url": "https://go.example/abc234"})
    tracker_mod.main(["add", "--sponsor", "glow", "--label", "x"])
    out = capsys.readouterr().out
    assert "?s=blog" in out and "?s=tt" not in out and "?s=ig" not in out


# ---- 블로그 사이트 ----

site_mod = importlib.import_module("pipeline.site")
demand_mod = importlib.import_module("pipeline.demand")
FAQ_BLOG = (f"# Rejuran explained\n\nIt uses polynucleotides [F1]. Evil <script>alert(1)</script> and "
            f"[bad](javascript:alert(1)).\n\n## FAQ\n\n### Does it hurt\n\nMost people feel mild discomfort [F1].\n\n"
            f"### How long is downtime?\n\nUsually 1-3 days.\n\n## Next\n\nText.\n\n{DISCLOSURE}")


def _approve(env, draft_id):
    human_mod.list_message("drafts")
    ids = common.load_json(common.content_dir("drafts") / "_batch.json")["ids"]
    human_mod.apply(f"{ids.index(draft_id) + 1} 승인", confirm=True)


@pytest.fixture
def site_env(env, tmp_path, monkeypatch):
    monkeypatch.setenv("SKIN_SITE_DIR", str(tmp_path / "dist"))
    monkeypatch.delenv("TRACKER_URL", raising=False)
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": "skinbound.example"})
    return env


def test_medical_facts_link_inline_travel_facts_use_footnotes():
    facts = [{"id": "F1", "url": "https://www.aad.org/a", "source_title": "AAD", "kind": "downtime"},
             {"id": "F2", "url": "https://english.visitkorea.or.kr/x", "source_title": "VisitKorea", "kind": "travel"},
             {"id": "F3", "url": "https://www.aad.org/a", "source_title": "AAD", "kind": "risk"}]
    html_out, sources = site_mod._numbered_sources("Redness lasts 1-3 days [F1]. The palace opens at 9 [F2]. "
                                                   "Bruising may occur [F3].", facts)
    assert html_out.count('href="https://www.aad.org/a"') == 2 and "[1 · aad.org]" in html_out  # 같은 출처는 같은 번호
    assert '<a href="#src-2">[2]</a>' in html_out  # 여행 정보는 글 아래 목록으로
    assert [s["url"] for s in sources] == ["https://www.aad.org/a", "https://english.visitkorea.or.kr/x"]


def test_naver_trends_rank_page_and_post_line(site_env, tmp_path, monkeypatch):
    nt = importlib.import_module("pipeline.naver_trends")
    today = date.today()
    months = nt.month_list(today, 13)
    true = {"aqua_peel": [400] * 13, "botox": [200] * 13, "rejuran": [50] * 12 + [100], "juvelook": [90] * 12 + [80]}
    calls = []

    def api(body):                                              # 실제 API 처럼: 요청마다 가장 큰 값이 100
        keys = [g["groupName"] for g in body["keywordGroups"]]
        calls.append(keys)
        assert len(keys) <= 5 and keys[0] == "botox" and body["timeUnit"] == "month" and body["startDate"] == f"{months[0]}-01"
        rows = {k: true.get(k, [10] * 13) for k in keys}
        top = max(max(v) for v in rows.values())
        return {"results": [{"title": k, "data": [{"period": f"{m}-01", "ratio": v / top * 100} for m, v in zip(months, rows[k])]}
                            for k in keys]}
    nt.set_caller(api)
    try:
        data = nt.refresh(today)
    finally:
        nt.set_caller(None)
    assert len(calls) == 5 and data["month"] == months[-1] and len(data["items"]) == 18
    by = {it["key"]: it for it in data["items"]}
    # 요청이 달라도(아쿠아필은 마지막 요청) 기준 주제어로 눈금이 맞는다
    assert (by["aqua_peel"]["rank"], by["botox"]["rank"], by["rejuran"]["rank"], by["juvelook"]["rank"]) == (1, 2, 3, 4)
    assert (by["aqua_peel"]["index"], by["botox"]["index"], by["rejuran"]["index"], by["titanium"]["index"]) == (100, 50, 25, 2.5)
    assert by["rejuran"]["prev_rank"] == 4 and by["rejuran"]["change"] == 100.0 and by["botox"]["change"] == 0
    prev = nt.month_label(months[-2], year=False)
    line = f"Rejuran ranks 3rd of the 18 treatments we track (index 25, where the most-searched is 100), up from 4th in {prev}."
    assert nt.sentence(by["rejuran"], data) == line
    assert nt.sentence(by["botox"], data).endswith(f"unchanged from {prev}.") and nt.ordinal(11) == "11th" and nt.ordinal(22) == "22nd"
    up, down = nt.movers(data)
    assert up["key"] == "rejuran" and down["key"] == "juvelook"
    text = nt.summary(data, published=False)
    assert "3. 리쥬란 25 (▲1, +100%)" in text and "trends_page 가 꺼져" in text

    site_env.responses["blog"] = blog(FAQ_BLOG)
    approved = make_draft(site_env)
    review_mod.review(common.content_dir("drafts") / approved, fetch=ok_fetch)
    _approve(site_env, approved)
    dist = tmp_path / "dist"
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "trends_page": False})
    site_mod.build()                                            # trends_page 꺼짐 → 아무것도 안 나감
    assert "Search interest in Korea" not in (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert not (dist / "trends").exists() and "/trends/" not in (dist / "sitemap.xml").read_text(encoding="utf-8")

    older = {**data, "month": months[-2], "months": months[:-1]}                         # 지난 달 판도 남아 있다
    common.save_json(nt.store_dir() / f"{months[-2]}.json", older)
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": "skinbound.example", "trends_page": True})
    site_mod.build()
    post = (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert line in post and 'href="/trends/"' in post and "not a measure of results, safety" in post
    page = (dist / "trends" / "index.html").read_text(encoding="utf-8")
    assert nt.month_label(months[-1]) in page and '<a href="/rejuran/">Rejuran explained</a>' in page     # 순위 → 우리 글
    assert "Search interest is not treatment volume" in page and "NAVER DataLab" in page and "리쥬란" in page
    assert "Related guides" in page and "Our guides" not in page  # 사후관리 글도 붙으니 "관련 글" (2026-11-21)
    assert ".csv" not in page and f'href="/trends/{months[-2]}/"' in page                # 원자료 내려받기 없음, 지난 달 링크
    assert '"license": "https://skinbound.example/trends/#terms"' in page and 'id="terms"' in page   # Dataset 권장 항목
    assert "we do not publish or redistribute the underlying NAVER data" in page
    assert (dist / "trends" / months[-2] / "index.html").exists()
    assert "https://skinbound.example/trends/" in (dist / "sitemap.xml").read_text(encoding="utf-8")
    assert "Korea treatment search trends" in (dist / "llms.txt").read_text(encoding="utf-8")
    assert line in (dist / "rejuran" / "index.md").read_text(encoding="utf-8")
    log_file = site_mod.content_log_file()
    assert not common.load_json(log_file)[approved]["updated_at"]                        # 문장이 붙어도 글 수정일은 그대로
    # 약관 7.3④: 광고(코스 광고 카드·제휴 링크)가 있는 글에는 문장을 넣지 않는다
    monkeypatch.setattr(site_mod, "route_ad_sponsor", lambda p: {"id": "ad"})
    monkeypatch.setattr(site_mod, "route_ad_html", lambda *a, **k: "", raising=False)
    site_mod.build()
    assert line not in (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    monkeypatch.setattr(site_mod, "route_ad_sponsor", lambda p: None)

    posts = site_mod.collect_posts()
    assert [it["key"] for it in nt.post_items(posts[0], data)] == ["rejuran"]
    ad = {**posts[0], "draft": {**posts[0]["draft"], "sponsor": {"id": "glow", "name_en": "Glow"}}}
    assert nt.post_items(ad, data) == [] and nt.post_html(ad, data) == ""                 # 스폰서 글에는 인기 문장 없음
    assert nt.item_posts(by["rejuran"], [ad]) == []                                      # 순위 페이지가 잇는 글에도 없음
    assert nt.current([data], today) is data
    assert nt.current([data], today + timedelta(days=100)) is None                       # 묵은 데이터로 "지금" 이라 하지 않는다
    monkeypatch.delenv("NAVER_CLIENT_ID", raising=False)
    assert nt.main(["refresh"]) == 0                                                     # 키 없으면 크론은 조용히 지나간다
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("시술 트렌드") == {"args": ["pipeline.naver_trends", "show"]}


def test_site_publishes_only_approved_posts(site_env, tmp_path):
    site_env.responses["blog"] = blog(FAQ_BLOG)
    approved = make_draft(site_env)
    draft_mod.create("2026-W40", 2, TOPICS["topics"][1])  # 검수 대기 — 게시되면 안 됨
    review_mod.review(common.content_dir("drafts") / approved, fetch=ok_fetch)
    _approve(site_env, approved)
    result = site_mod.build()
    assert result["posts"] == 1
    dist = tmp_path / "dist"
    post = (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert "<script>alert" not in post and "&lt;script&gt;" in post       # 원시 HTML 차단
    assert "javascript:" not in post
    # 의료 정보: 문장 옆 번호가 출처 페이지로 바로 연결 (도메인 표시) + 글 아래 출처 목록에도
    assert f'<a href="{URL}" rel="noopener" target="_blank" title="Source: PubMed">[1 · pubmed.ncbi.nlm.nih.gov]</a>' in post
    assert 'id="src-1"' in post
    assert post.count("<h1>") == 1
    ld = [json.loads(m) for m in re.findall(r'<script type="application/ld\+json">(.*?)</script>', post)]
    assert ld[0]["citation"] == [URL] and "MedicalWebPage" in ld[0]["@type"]
    crumbs = ld[1]["itemListElement"]
    assert ld[1]["@type"] == "BreadcrumbList" and [c["item"] for c in crumbs] == ["https://skinbound.example/", "https://skinbound.example/rejuran/"]
    assert ld[2]["@type"] == "FAQPage" and ld[2]["mainEntity"][0]["name"] == "Does it hurt?"
    assert "https://skinbound.example/rejuran/" in (dist / "sitemap.xml").read_text(encoding="utf-8")
    assert "rejuran" in (dist / "llms.txt").read_text(encoding="utf-8")
    assert "Allow: /" in (dist / "robots.txt").read_text(encoding="utf-8")
    # 개편 2단계 (2026-12-23): 도입부 → Short answer 상자를 요약 상자·본문보다 먼저, 휴대폰에선 목차 접기, 정책 페이지
    assert '<section class="short"><p class="label">Short answer</p>' in post
    assert post.index('class="short"') < post.index('<h2 id="faq"')
    assert '<details class="toc" open>' in post and "matchMedia" in post
    policies = (dist / "policies" / "index.html").read_text(encoding="utf-8")
    assert all(f'id="{a}"' in policies for a in ("independent-guides", "clinic-lists", "ad-cards", "sponsored", "affiliate", "money"))
    assert 'id="booking-help"' in policies and "It is not registered yet" in policies       # 등록 전이라고 밝힌다
    assert 'href="/policies/">Editorial &amp; advertising policy</a>' in post                 # 꼬리말
    assert "https://skinbound.example/policies/" in (dist / "sitemap.xml").read_text(encoding="utf-8")
    assert "/policies/" in (dist / "llms.txt").read_text(encoding="utf-8")


def test_collapse_refs_keeps_one_number_per_run_of_same_source():
    facts = [{"id": "F1", "url": "https://a"}, {"id": "F2", "url": "https://b"}, {"id": "F3", "url": "https://a"}]
    c = site_mod.collapse_refs
    assert c("A says x [F1]. It adds y [F1]. B says z [F2].", facts) == "A says x. It adds y [F1]. B says z [F2]."
    assert c("A says x [F1]. Ask your clinic. It adds y [F1].", facts) == "A says x [F1]. Ask your clinic. It adds y [F1]."  # 출처 없는 문장이 끼면 그대로
    assert c("Two facts [F1] [F3].", facts) == "Two facts [F3]."                                 # 같은 출처 번호가 나란히
    assert c("| a [F1] | b [F1] |", facts) == "| a [F1] | b [F1] |"                              # 표는 칸마다
    assert c("- one [F1]\n- two [F1]", facts) == "- one [F1]\n- two [F1]"                        # 줄(목록 항목)마다 남긴다
    assert site_mod.short_answer({"created_at": "2026-11-21T00:00:00+00:00"})
    assert not site_mod.short_answer({"created_at": "2026-11-20T23:00:00+00:00"})              # 직답 규칙 전 글은 상자 없이
    assert not site_mod.short_answer({"created_at": "2026-12-01", "sponsor": {"id": "x"}})


def test_site_sponsored_post_labels_and_tracked_link(sponsored, tmp_path, monkeypatch):
    monkeypatch.setenv("SKIN_SITE_DIR", str(tmp_path / "dist"))
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": ""})
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    monkeypatch.setattr(tracker_mod, "_request", lambda *a, **k: {"code": "abc234", "url": "https://go.example/abc234"})
    draft_id = make_sponsored(sponsored)
    review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
    human_mod.list_message("drafts")
    human_mod.apply("1 병원확인\n1 승인", confirm=True)
    site_mod.build()
    post = (tmp_path / "dist" / "rejuran" / "index.html").read_text(encoding="utf-8")  # blog.slug
    assert "Sponsored · Ad by Glow Skin Clinic" in post and "advertisement by Glow Skin Clinic" in post
    assert 'href="https://go.example/abc234?s=blog" rel="sponsored noopener"' in post
    assert '"sponsor": {"@type": "MedicalOrganization"' in post
    assert not (tmp_path / "dist" / "sitemap.xml").exists()                # 도메인 없으면 sitemap 생략
    assert "Sponsored" in (tmp_path / "dist" / "index.html").read_text(encoding="utf-8")


def test_partners_page_is_opt_in_korean_and_noindex(site_env, tmp_path, monkeypatch):
    out = tmp_path / "dist"
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": "skinbound.example", "partners_page": False})
    site_mod.build(out)                                                                  # 끄면 페이지도 꼬리말 링크도 없다
    assert not (out / "partners").exists() and "/partners/" not in (out / "index.html").read_text(encoding="utf-8")
    assert common.load_yaml("site.yaml")["partners_page"] is True                        # 2026-11-10 운영자 결정으로 공개
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": "skinbound.example"})
    site_mod.build(out)
    page_html = (out / "partners" / "index.html").read_text(encoding="utf-8")
    assert '<html lang="ko"' in page_html and 'content="noindex"' in page_html
    assert "정액" in page_html and "환자 소개는 하지 않습니다" in page_html
    assert '/partners/' in (out / "index.html").read_text(encoding="utf-8")                # 꼬리말 링크
    assert "/partners/" not in (out / "sitemap.xml").read_text(encoding="utf-8") if (out / "sitemap.xml").exists() else True


def test_glance_uses_only_cited_verified_facts():
    facts = [{"id": "F1", "kind": "mechanism", "text": "It targets pigment.", "url": "https://www.ncbi.nlm.nih.gov/a"},
             {"id": "F2", "kind": "sessions", "text": "Usually 10-12 sessions.", "url": "https://www.ncbi.nlm.nih.gov/a"},
             {"id": "F3", "kind": "risk", "text": "Watch for patchy lightening.", "url": "https://www.aad.org/b"},
             {"id": "F4", "kind": "downtime", "text": "Not cited anywhere.", "url": "https://www.aad.org/b"},
             {"id": "F5", "kind": "travel", "text": "A park.", "url": "https://english.visitseoul.net/c"}]
    draft = {"facts": facts, "blog": {"markdown": "A [F1]. B [F2]. C [F3]. D [F5]."}}
    _, sources = site_mod._numbered_sources(draft["blog"]["markdown"], facts)
    box = site_mod.glance_html(draft, sources)
    assert "It targets pigment." in box and "Usually 10-12 sessions." in box and "Watch for patchy lightening." in box
    assert "Not cited anywhere." not in box and "A park." not in box                   # 인용 안 된 사실·여행 정보는 빼고
    assert "2 · aad.org" in box                                                      # 본문과 같은 출처 번호
    assert site_mod.glance_html({**draft, "blog": {"markdown": "A [F1]."}}, sources) == ""   # 3개 미만이면 상자 없음
    # 아픈 정도·걸리는 시간이 먼저, 원리는 뒤 (2026-11-21)
    facts += [{"id": "F6", "kind": "pain", "text": "Numbing cream is applied first.", "url": "https://www.aad.org/b"},
              {"id": "F7", "kind": "duration", "text": "A session takes about 20 minutes.", "url": "https://www.aad.org/b"}]
    draft = {"facts": facts, "blog": {"markdown": "A [F1]. B [F2]. C [F3]. E [F6]. F [F7]."}}
    _, sources = site_mod._numbered_sources(draft["blog"]["markdown"], facts)
    box = site_mod.glance_html(draft, sources)
    assert box.index("What it feels like") < box.index("How long it takes") < box.index("Typical course") < box.index("What it is")
    assert site_mod.source_type("https://www.ncbi.nlm.nih.gov/pmc/x") == "Peer-reviewed"
    assert site_mod.source_type("https://www.fda.gov/x") == "Government" and site_mod.source_type("https://blog.example") == ""


def test_site_deploy_only_when_changed(site_env, monkeypatch):
    import subprocess
    calls = []
    monkeypatch.setattr(site_mod.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    approved = make_draft(site_env)
    review_mod.review(common.content_dir("drafts") / approved, fetch=ok_fetch)
    _approve(site_env, approved)
    msg = site_mod.deploy()
    assert "새 글: https://skinbound.example/rejuran/" in msg and len(calls) == 1
    assert "deploy" in calls[0] and "--assets" in calls[0] and "pages" not in calls[0]  # Workers 정적 자산 배포
    assert calls[0][calls[0].index("--name") + 1] == common.load_yaml("site.yaml")["cloudflare_project"]
    assert site_mod.deploy() == "" and len(calls) == 1  # 바뀐 것 없음 → 배포·알림 없음
    built = site_mod.build()                               # 글은 그대로고 화면(CSS 등)만 바뀐 배포
    monkeypatch.setattr(site_mod, "build", lambda: {**built, "hash": built["hash"] + "x"})
    assert site_mod.deploy() == "" and len(calls) == 2     # 배포는 하되 글이 그대로면 알리지 않는다 (2026-12-08)


# ---- 초기 주제 목록 (seed) ----

def test_seed_topics_are_valid_and_compliant():
    seeds = common.load_yaml("seed_topics.yaml")["topics"]
    axes = common.load_yaml("channels.yaml")["content_axes"]
    banned = review_mod.load_banned()
    ids = [s["id"] for s in seeds]
    assert len(ids) == len(set(ids)) and len(seeds) >= 20
    for s in seeds:
        assert s["axis"] in axes and s["title"] and s["angle"] and s["hook"], s["id"]
        text = f"{s['title']}\n{s['hook']}\n{s['angle']}"
        hits = [term for term, pat in banned if pat.search(text)]
        assert not hits, (s["id"], hits)
        patterns = [label for kind, label, pat in review_mod.RULE_PATTERNS if pat.search(text)
                    and kind in ("clinic_name", "doctor_name", "phone", "booking", "credential", "testimonial")]
        assert not patterns, (s["id"], patterns)


def test_from_seed_order_and_reuse(env):
    week1 = topics_mod.from_seed("2026-W40", 3)
    ids = [t["seed_id"] for t in week1["topics"]]
    assert "rejuran-explained" in ids                                      # 관심도 5 + wave 1
    scores = [t["demand"]["score"] for t in week1["topics"]]
    assert scores == sorted(scores, reverse=True) and "관심도" in week1["topics"][0]["demand"]["reason"]
    assert "📈 수요" in topics_mod.telegram_message("2026-W40", week1["topics"])
    common.save_json(common.content_dir("topics") / "2026-W40.json", week1)
    rejuran = next(t for t in week1["topics"] if t["seed_id"] == "rejuran-explained")
    draft_mod.create("2026-W40", 1, rejuran)                                # rejuran 만 초안으로
    week2 = topics_mod.from_seed("2026-W41", 3)
    assert "rejuran-explained" not in [t["seed_id"] for t in week2["topics"]]
    common.save_json(common.content_dir("topics") / "2026-W41.json", week2)
    twice = set(ids[1:]) & {t["seed_id"] for t in week2["topics"]}
    week3 = topics_mod.from_seed("2026-W42", 5)                             # 두 번 제안하고 안 고른 주제는 제외
    assert twice and not twice & {t["seed_id"] for t in week3["topics"]}


def test_topics_already_answered_elsewhere_go_down():
    # 한 원출처가 질문 전체에 답하는 주제는 수요가 같아도 뒤로 (2026-11-20)
    raw = [{"title": "Botox downtime", "axis": "procedure", "angle": "a", "keywords": [], "answered_elsewhere": True},
           {"title": "Botox and soju night", "axis": "procedure", "angle": "a", "keywords": [], "answered_elsewhere": "yes"}]
    topics = topics_mod.validate(raw, ["procedure"])
    assert [t["answered_elsewhere"] for t in topics] == [True, False]  # true 만 인정
    ranked = topics_mod.annotate(topics, demand_mod.all_scores())
    assert ranked[0]["title"] == "Botox and soju night" and "원출처가 이미 답함" in ranked[1]["demand"]["reason"]
    assert "📚원출처 있음" in topics_mod.telegram_message("2026-W48", ranked)


def test_seed_week_limits_same_procedure():
    topics = [{"title": f"Rejuran {i}", "keywords": [], "axis": "procedure", "angle": "a"} for i in range(4)]
    topics.append({"title": "Botox basics", "keywords": [], "axis": "procedure", "angle": "a"})
    tables = demand_mod.all_scores()
    picked = topics_mod.pick(topics_mod.annotate(topics, tables), 3)
    assert sorted(t["title"] for t in picked) == ["Botox basics", "Rejuran 0", "Rejuran 1"]


def test_demand_blends_our_traffic(site_env, monkeypatch):
    approved = make_draft(site_env)                                        # rejuran 글 게시
    review_mod.review(common.content_dir("drafts") / approved, fetch=ok_fetch)
    _approve(site_env, approved)
    prior = demand_mod.scores()
    assert prior["rejuran"]["data_weight"] == 0 and prior["thermage_rf"]["score"] == 1.0
    assert prior["rejuran"]["score"] < 1.0                                 # 최근에 쓴 시술은 조금 낮춤
    monkeypatch.setattr(demand_mod, "page_views", lambda s, e: {"/rejuran/": 3000})
    data = demand_mod.scores()
    assert data["rejuran"]["views"] == 3000 and data["rejuran"]["data_weight"] == 0.7
    assert data["thermage_rf"]["data_weight"] == 0                         # 글 없는 시술은 사전값 유지
    assert "조회 3000" in demand_mod.reason(data["rejuran"])
    assert "Rejuran" in demand_mod.prompt_block({"procedures": data})


def test_topic_research_prompt_includes_demand(env):
    topics_mod.build("2026-W40", 3)
    assert "Audience demand by procedure" in env.calls[0][1] and "Thermage" in env.calls[0][1]


def test_sponsored_post_always_links_official_site(sponsored, tmp_path, monkeypatch):
    sponsored.responses["blog"] = blog(f"# Rejuran at Glow\n\nGlow Skin Clinic offers Rejuran [F1]. Results vary; consult a doctor.")
    draft_id = make_sponsored(sponsored)
    md = common.load_draft(common.content_dir("drafts") / draft_id)["blog"]["markdown"]
    assert md.rstrip().endswith("(https://www.glow-clinic.example)")      # 모델이 빠뜨려도 코드가 추가
    assert [f.message for f in review_mod.check_rules(common.load_draft(common.content_dir("drafts") / draft_id))[0]] == []
    monkeypatch.setenv("SKIN_SITE_DIR", str(tmp_path / "dist"))
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": ""})
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    monkeypatch.setattr(tracker_mod, "_request", lambda *a, **k: {"code": "zz2345", "url": "https://go.example/zz2345"})
    review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
    human_mod.list_message("drafts")
    human_mod.apply("1 병원확인\n1 승인", confirm=True)
    site_mod.build()
    post = (tmp_path / "dist" / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert 'href="https://go.example/zz2345?s=blog" rel="sponsored noopener"' in post


@pytest.mark.parametrize("sentence,blocked", [
    ("This cica cream heals acne scars.", True),
    ("It works like Botox in a jar.", True),
    ("A medical-grade serum for recovery.", True),
    ("Cosmetics can't legally claim to treat skin conditions.", False),
    ("Panthenol is described by makers as soothing and moisturizing.", False),
])
def test_cosmetic_claims_blocked_only_in_skincare(sentence, blocked):
    base = {"facts": [{"id": "F1", "text": "x", "url": URL}], "shortform": script(voice=sentence), "blog": blog()}
    msgs = [f.message for f in review_mod.check_rules({**base, "content_type": "skincare"})[0]]
    assert any("화장품법" in m for m in msgs) == blocked, msgs
    other = [f.message for f in review_mod.check_rules({**base, "content_type": "procedure"})[0]]
    assert not any("화장품법" in m for m in other)


def test_registry_box_in_neutral_posts_with_tracking(site_env, tmp_path, monkeypatch):
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []
    monkeypatch.setattr(tracker_mod, "_request",
                        lambda m, p, body=None, query=None: made.append(body) or {"code": "reg234", "url": "https://go.example/reg234"})
    approved = make_draft(site_env)
    review_mod.review(common.content_dir("drafts") / approved, fetch=ok_fetch)
    _approve(site_env, approved)
    site_mod.build()
    post = (tmp_path / "dist" / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert "Looking for a clinic?" in post and 'href="https://go.example/reg234?s=blog"' in post
    assert made[0]["target_url"] == site_mod.REGISTRY_URL and made[0]["sponsor_id"] is None
    assert made[0]["label"].startswith("registry: ")                      # 글마다 따로 센다
    meta = site_mod.load_tracked_links()[site_mod.registry_key(approved)]
    assert meta["kind"] == "registry" and meta["code"] == "reg234" and meta["axis"] and meta["slug"] == "rejuran"
    site_mod.build()
    assert len(made) == 1  # 추적 링크는 한 번만 만든다


def test_tracked_links_reads_legacy_format(site_env):
    common.save_json(common.content_dir() / "site" / "tracked_links.json", {"_registry": "https://go.example/old?s=blog"})
    assert site_mod.load_tracked_links() == {"_registry": {"url": "https://go.example/old?s=blog"}}


def test_no_registry_box_in_sponsored_or_skincare(sponsored, tmp_path, monkeypatch):
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": "", "analytics_token": "abc"})
    post = {"draft": {**common.load_draft(common.content_dir("drafts") / make_sponsored(sponsored))}, "slug": "x", "date": "2026-10-01"}
    assert "Looking for a clinic?" not in site_mod.render_post(site_mod.config(), post)
    post["draft"] = {**post["draft"], "sponsor": None, "content_type": "skincare"}
    html_out = site_mod.render_post(site_mod.config(), post)
    assert "Looking for a clinic?" not in html_out
    assert "static.cloudflareinsights.com/beacon.min.js" in html_out and "&quot;token&quot;: &quot;abc&quot;" in html_out


# ---- 무상 파일럿 ----

PILOT = {**SPONSOR, "contract": {"type": "pilot", "start": "2026-01-01", "end": "2026-06-30"}}


def test_pilot_contract_is_short_and_labeled_as_ad(env, tmp_path):
    with pytest.raises(sponsors_mod.SponsorError, match="파일럿"):
        sponsors_mod.validate({**PILOT, "contract": {"type": "pilot", "start": "2026-01-01", "end": "2026-12-31"}})
    pilot = sponsors_mod.validate(PILOT)
    assert sponsors_mod.short_disclosure(pilot).startswith("Partner content with Glow Skin Clinic · Advertisement")
    assert "advertisement by Glow Skin Clinic (unpaid pilot" in sponsors_mod.blog_disclosure(pilot)
    assert "free of charge" in sponsors_mod.rules_text(pilot) and "flat fee" not in sponsors_mod.rules_text(pilot)


def test_pilot_draft_passes_sponsor_checks_and_report_marks_pilot(sponsored, tmp_path, monkeypatch):
    write_sponsors(tmp_path, {**PILOT, "contract": {"type": "pilot", "start": str(date.today()),
                                                     "end": str(date.today() + timedelta(days=90))}})
    draft = common.load_draft(common.content_dir("drafts") / make_sponsored(sponsored))
    assert draft["blog"]["markdown"].startswith("> **Partner content — this is an advertisement by Glow Skin Clinic")
    assert [f.message for f in review_mod.check_rules(draft)[0]] == []
    draft["blog"]["markdown"] = draft["blog"]["markdown"].split("\n\n", 1)[1]
    assert any("광고 표시 없음" in f.message for f in review_mod.check_rules(draft)[0])
    post = site_mod.render_post({**common.load_yaml("site.yaml"), "domain": ""}, {"draft": draft, "slug": "x", "date": "2026-10-01"})
    assert "Partner · Ad by Glow Skin Clinic" in post
    data = {"from": "2026-10-01", "to": "2026-10-31", "totals": {"clicks": 0, "unique_daily": 0, "bots": 0},
            "by_source": [], "by_link": [], "by_country": [], "by_day": []}
    report = tracker_mod.sponsor_report(draft["sponsor"], "2026-10", data)
    assert "무상 파일럿" in report and "병원 사이트 도착" in report


# ---- 유입 분석 ----

analytics_mod = importlib.import_module("pipeline.analytics")


def test_procedure_tagging():
    procs = analytics_mod.load_procedures()
    assert analytics_mod.tag({"title": "What is Rejuran? PN skin boosters explained"}, procs)[:1] == ["rejuran"]
    assert "acne_scar" in analytics_mod.tag({"title": "Acne scars in Korea", "slug": "acne-scars"}, procs)
    assert analytics_mod.tag({"title": "Planning a Seoul trip", "keywords": ["k-eta"]}, procs) == ["travel"]
    assert analytics_mod.tag({"title": "Opinion"}, procs) == ["other"]
    assert "rejuran" not in analytics_mod.tag({"title": "Open hours"}, procs)  # pn 은 단어 단위


def test_analytics_report_joins_links_and_procedures(env, tmp_path, monkeypatch):
    links = {
        "_registry:2026-W40-01-rejuran": {"url": "u", "code": "reg111", "kind": "registry", "draft_id": "2026-W40-01-rejuran",
                                          "slug": "rejuran", "date": "2026-10-01", "title": "What is Rejuran?", "axis": "procedure",
                                          "keywords": ["rejuran"], "sponsor_id": None, "contract": None},
        "_registry:2026-W40-02-ulthera": {"url": "u", "code": "reg222", "kind": "registry", "slug": "ulthera", "date": "2026-10-01",
                                          "title": "Ultherapy basics", "axis": "procedure", "keywords": []},
        "sp-glow-1": {"url": "u", "code": "sp1111", "kind": "sponsor", "draft_id": "sp-glow-1", "slug": "glow-rejuran",
                      "date": "2026-10-05", "title": "Rejuran at Glow", "axis": "sponsored", "keywords": [],
                      "sponsor_id": "glow", "contract": "pilot"},
        "_registry:later": {"url": "u", "code": "reg999", "kind": "registry", "date": "2026-12-01", "title": "Later"},
    }
    common.save_json(common.content_dir() / "site" / "tracked_links.json", links)
    rows = [
        {"day": "2026-10-02", "code": "reg111", "sponsor_id": None, "label": "", "target_url": site_mod.REGISTRY_URL,
         "source": "ai", "country": "US", "is_bot": 0, "clicks": 4, "unique_visitors": 3},
        {"day": "2026-10-09", "code": "sp1111", "sponsor_id": "glow", "label": "", "target_url": "https://glow",
         "source": "blog", "country": "SG", "is_bot": 0, "clicks": 6, "unique_visitors": 5},
        {"day": "2026-10-09", "code": "sp1111", "sponsor_id": "glow", "label": "", "target_url": "https://glow",
         "source": "other", "country": "US", "is_bot": 1, "clicks": 50, "unique_visitors": 1},
        {"day": "2026-10-10", "code": "manual", "sponsor_id": None, "label": "tiktok bio", "target_url": "https://skinbound.example",
         "source": "tiktok", "country": "TH", "is_bot": 0, "clicks": 2, "unique_visitors": 2},
    ]
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    calls = []
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None: calls.append((p, query)) or {"rows": rows})
    monkeypatch.setattr(analytics_mod, "reports_dir", lambda: tmp_path / "reports")
    assert analytics_mod.main(["report", "--month", "2026-10"]) == 0
    assert calls == [("/api/export", {"from": "2026-10-01", "to": "2026-10-31"})]
    md = (tmp_path / "reports" / "2026-10.md").read_text(encoding="utf-8")
    assert "| 의도: 등록기관 목록 클릭 | 4 |" in md and "| 도착: 파일럿 병원 사이트 | 6 |" in md
    assert "| 전체 클릭 (사람) | 12 |" in md                                  # 봇 50 제외
    assert "| Rejuran (PN skin booster) | 4 | 0 | 6 | 0 | 10 |" in md          # 중립 글 의도 + 파일럿 도착
    assert "| 의도(등록기관 목록) | 2 | 4 | 2.0 |" in md                          # 12월 글은 분모에서 제외, 클릭 0 인 글은 포함
    import csv
    data = list(csv.DictReader((tmp_path / "reports" / "2026-10.csv").open(encoding="utf-8")))
    assert len(data) == 3 and {r["kind"] for r in data} == {"registry", "pilot", "other"} and "attractions" in data[0]
    assert "## 관광지·지역별" in md
    assert "visitor" not in data[0] and data[0]["week"] == "2026-W40"


def test_clinic_click_report_is_a_separate_file_with_rules(env, tmp_path, monkeypatch, capsys):
    """2026-11-10: 병원별 클릭은 영업 자료로 쓴다 — 합산 리포트·CSV 와 다른 파일, 지킬 선을 파일에 적는다."""
    links = {
        "_clinic:a:1": {"url": "u", "code": "c1", "kind": "clinic", "clinic": "가까운피부과의원", "attraction": "coex", "title": "Coex walk"},
        "_clinic:b:1": {"url": "u", "code": "c2", "kind": "clinic", "clinic": "가까운피부과의원", "attraction": "bukchon", "title": "Bukchon walk"},
        "_clinic:a:2": {"url": "u", "code": "c3", "kind": "clinic", "clinic": "먼피부과의원", "attraction": "coex", "title": "Coex walk"},
        "_registry:a": {"url": "u", "code": "r1", "kind": "registry", "title": "Coex walk"},
    }
    common.save_json(common.content_dir() / "site" / "tracked_links.json", links)
    row = lambda code, clicks, **kw: {"day": "2026-10-05", "code": code, "source": "blog", "country": "US", "is_bot": 0,  # noqa: E731
                                      "clicks": clicks, "unique_visitors": clicks, **kw}
    rows = [row("c1", 3), row("c2", 2, day="2026-10-06", country="SG"), row("c3", 1), row("c1", 40, is_bot=1), row("r1", 9)]
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None: {"rows": rows})
    monkeypatch.setattr(analytics_mod, "reports_dir", lambda: tmp_path / "reports")
    assert analytics_mod.main(["clinics", "--month", "2026-10"]) == 0
    md = (tmp_path / "reports" / "clinics-2026-10.md").read_text(encoding="utf-8")
    assert "| 가까운피부과의원 | 5 | 5 | 2 | bukchon, coex | 2 | US 3, SG 2 |" in md        # 여러 글의 같은 병원은 합침, 봇 제외
    assert "| 먼피부과의원 | 1 |" in md and "병원 2곳 · 클릭 6" in md                       # 등록기관 목록 클릭은 병원 것이 아님
    assert "요금은 정액" in md and "도착까지" in md and "그 병원 줄만" in md
    assert "가까운피부과의원: 5" in capsys.readouterr().out
    assert analytics_mod.main(["report", "--month", "2026-10"]) == 0                       # 합산 리포트에는 여전히 병원명 없음
    for name in ("2026-10.md", "2026-10.csv"):
        assert "피부과의원" not in (tmp_path / "reports" / name).read_text(encoding="utf-8")


def test_analytics_silent_without_tracker(monkeypatch, capsys):
    monkeypatch.delenv("TRACKER_URL", raising=False)
    assert analytics_mod.main(["report"]) == 0 and capsys.readouterr().out == ""


# ---- 관광지 (소개·코스) ----

attractions_mod = importlib.import_module("pipeline.attractions")


def test_observation_day_places():
    catalog = attractions_mod.load()
    assert catalog["coex"]["observation_ok"] and catalog["gwangjang_market"]["observation_ok"]
    for aid in ("jjimjilbang", "gyeongbokgung", "k_hiking", "nami_day_trip", "jeju"):
        assert not catalog[aid]["observation_ok"], aid
    axes = common.load_yaml("channels.yaml")["content_axes"]
    assert "travel_guide" not in axes and "procedure_travel" in axes  # 관광지만 다루는 글은 하지 않는다 (2026-10-06)
    assert "travel_guide" in site_mod.REGISTRY_AXES  # 이미 게시된 글의 등록기관 안내는 유지


def test_travel_context_only_for_travel_axes(env):
    topic = {"title": "Seongsu-dong and Seoul Forest", "axis": "travel_guide", "keywords": ["seongsu"]}
    block = attractions_mod.context(topic)
    assert [ln for ln in block.split("\n") if ln.startswith("- ")][0].startswith("- Seongsu-dong & Seoul Forest")  # 주제에 걸린 곳이 맨 앞
    assert "OK for the observation day" in block and "visitkorea" in block and "half-day course" in block
    assert attractions_mod.context({"title": "Rejuran", "axis": "procedure"}) == ""
    draft_mod.create("2026-W40", 1, {**TOPICS["topics"][0], **topic})
    prompts = {stage: p for stage, p in env.calls}
    for stage in ("sources", "write_search"):
        assert "TRAVEL PLANNING DATA" in prompts[stage], stage
    assert "Place guides and routes" in prompts["write_search"]


def test_procedure_travel_itinerary_needs_observation_day():
    base = {"facts": [{"id": "F1", "text": "x", "url": URL}], "shortform": script(), "content_type": "procedure_travel"}
    plan = "# Trip\n\nDay 1: treatment [F1]. Day 2: Gyeongbokgung. Results vary; ask a licensed doctor.\n\n" + DISCLOSURE
    msgs = [f.message for f in review_mod.check_rules({**base, "blog": blog(plan)})[0]]
    assert any("관찰일" in m for m in msgs)
    ok = plan.replace("Day 2: Gyeongbokgung.", "Day 2: an observation day at COEX.")
    assert not any("관찰일" in f.message for f in review_mod.check_rules({**base, "blog": blog(ok)})[0])


def test_travel_topics_compete_on_attraction_demand(env):
    tables = demand_mod.all_scores()
    score, focus, why = demand_mod.topic_score({"title": "Seongsu-dong and Seoul Forest: a half-day guide"}, tables)
    assert focus == "attractions:seongsu" and score >= 1.0 and "Seongsu" in why
    assert demand_mod.topic_score({"title": "Your first consultation"}, tables)[1] == "procedures:other"
    assert "Places & areas:" in demand_mod.prompt_block(tables)
    week = topics_mod.from_seed("2026-W40", 6, tables)
    assert not any(t["axis"] == "travel_guide" for t in week["topics"])  # 관광 전용 주제는 후보에서 빠진다
    assert any(t["axis"] == "procedure_travel" for t in week["topics"])  # 관광지 수요는 시술 × 여행으로


def test_weekly_topics_follow_axis_quota(env):
    week = topics_mod.from_seed("2026-W40", 10)
    axes = Counter(t["axis"] for t in week["topics"])
    assert len(week["topics"]) == 10 and axes["procedure_travel"] == 4 and axes["skincare"] == 2  # 2026-12-24: 시술 × 여행 4개 (주 2편)
    assert axes["how_to"] == 2                                                   # 2026-11-26: 화요일 "Before you book" 칸
    assert topics_mod.schedule_hint().startswith("📅 다음 주 블로그 월·화·수·목·금 5편 — 요일마다 1개씩 5개")
    scores = [t["demand"]["score"] for t in week["topics"]]
    assert scores == sorted(scores, reverse=True)  # 메시지는 수요 점수 순


def test_quota_fills_from_other_groups_when_short():
    topics = [{"axis": "procedure", "title": f"p{i}", "demand": {"score": 1 - i / 10, "focus": f"procedures:p{i}"}}
              for i in range(6)] + [{"axis": "procedure_travel", "title": "t", "demand": {"score": 0.1, "focus": "x:t"}}]
    picked = topics_mod.pick(topics, 6)
    assert [t["title"] for t in picked] == ["p0", "p1", "p2", "p3", "p4", "t"]  # 여행 1개뿐 → 시술로 채움
    info = topics_mod.quota(8)[0][1]
    assert topics_mod.quota(12) == [("info", info, 3), ("before_you_book", ["how_to"], 2), ("procedure_travel", ["procedure_travel"], 5),
                                    ("skincare", ["skincare"], 2)]
    assert [k for *_, k in topics_mod.quota(3)] == [1, 1, 1, 0]                   # 모자라면 앞 그룹부터 — 시술 정보가 0이 되지 않게
    assert [k for *_, k in topics_mod.quota(6)] == [1, 1, 3, 1]



def test_topic_bank_refills_short_groups_only(env):
    have = topics_mod.unused_by_group()
    target = have["procedure_travel"] + 2                                    # 여행 2칸만 비게 (실제 seed 수와 무관하게)
    short = {name for name, _, _ in topics_mod.quota(8) if have[name] < target}
    assert have["skincare"] < target
    env.responses["topics"] = {"topics": [
        {"title": "Packing sunscreen for a Busan beach trip after laser", "axis": "procedure_travel", "angle": "a", "why_now": "w"},
        {"title": "Mild cleansers at Olive Young after a peel", "axis": "skincare", "angle": "a", "why_now": "w"},
        {"title": "Mild cleansers at Olive Young after a peel", "axis": "skincare", "angle": "dup", "why_now": "w"},  # 같은 제목은 한 번만
        {"title": "Seoul palace walking guide", "axis": "travel_guide", "angle": "a", "why_now": "w"},              # 다루지 않는 축
    ]}
    env.responses["topics"]["topics"] += [
        {"title": "Lip filler swelling and hot broth", "axis": "procedure_travel", "angle": "hot broth causes swelling", "why_now": "w"},
        {"title": "Christmas market walk after fillers", "axis": "procedure_travel", "angle": "a", "why_now": "w"}]
    # 교차 검증(Claude): 그대로·고침·행사 기간·제외 (2026-11-28)
    env.responses["topic_check"] = {"topics": [
        {"id": "bank-packing-sunscreen-for-a-busan-beach-trip-after-las", "verdict": "keep", "reason": "ok"},
        {"id": "bank-mild-cleansers-at-olive-young-after-a-peel", "verdict": "fix", "reason": "숫자 뺌", "angle": "fixed angle"},
        {"id": "bank-christmas-market-walk-after-fillers", "verdict": "keep", "reason": "기간 확인",
         "event": {"name": "Xmas market", "start": "2026-12-01", "end": "2026-12-23", "source": "https://visitseoul.net/x"}},
        {"id": "bank-lip-filler-swelling-and-hot-broth", "verdict": "drop", "reason": "근거 없음"}]}
    ids = topics_mod.refill(target)
    bank = {t["id"]: t for t in common.load_json(topics_mod.bank_path())["topics"]}
    assert len(ids) == 4 and all(i.startswith("bank-") and bank[i]["wave"] == 2 for i in ids)
    assert bank["bank-mild-cleansers-at-olive-young-after-a-peel"]["angle"] == "fixed angle"
    assert bank["bank-lip-filler-swelling-and-hot-broth"]["checked"] == "drop"
    assert [s for s, *_ in env.calls].count("topic_check") == 2                  # 1차: 여행 2칸 중 1개 제외 → 2차 조사로 한 칸 더 → 다시 검증
    msg = topics_mod.bank_message(ids)
    assert "교차 검증 통과 3 · 제외 1" in msg and "❌ Lip filler swelling and hot broth — 근거 없음" in msg and "12/01~12/23" in msg
    assert short
    titles = lambda week: {t["title"] for t in topics_mod.from_seed(week, 200)["topics"]}
    assert "Packing sunscreen for a Busan beach trip after laser" in titles("2026-W40")   # 은행 주제도 주간 후보로
    assert "Lip filler swelling and hot broth" not in titles("2026-W50")                  # 제외된 주제는 안 나옴
    assert "Christmas market walk after fillers" not in titles("2026-W40")                # 행사 기간 밖 (9월)
    week50 = topics_mod.from_seed("2026-W50", 200)["topics"]
    xmas = next(t for t in week50 if t["title"] == "Christmas market walk after fillers")
    assert "기간 한정" in xmas["demand"]["reason"] and "🗓 Xmas market 12/01~12/23" in topics_mod.telegram_message("2026-W50", [xmas])
    assert "Christmas market walk after fillers" not in titles("2026-W52")                # 끝나기 3일 안쪽 주는 빠짐
    assert not any("checked" in t or "added" in t for t in week50)
    assert not list((topics_mod.content_dir("topics")).glob("*.json"))          # 주차 파일 목록에 안 섞임
    env.responses["topics"] = {"topics": []}
    assert topics_mod.refill(0) == []                                            # 다 차 있고 검증할 것도 없으면 조사하지 않음
    # 검증 전 주제는 후보에 안 나오고, 한도로 검증이 멈추면 다음 실행 때
    bank_data = common.load_json(topics_mod.bank_path())
    bank_data["topics"].append({"id": "bank-new", "axis": "skincare", "title": "Unchecked sunscreen", "angle": "a", "why_now": "w"})
    common.save_json(topics_mod.bank_path(), bank_data)
    assert "Unchecked sunscreen" not in titles("2026-W50")
    env.responses["topic_check"] = {"topics": []}
    assert topics_mod.check_bank() == [] and "checked" not in common.load_json(topics_mod.bank_path())["topics"][-1]

# ---- 관광지 트렌드 ----

trends_mod = importlib.import_module("pipeline.trends")
TREND_SCAN = {
    "attractions": [
        {"id": "ddp", "trend": 90, "why": "Viral light show", "sources": ["https://english.visitseoul.net/x"]},
        {"id": "hongdae", "trend": 80, "why": "no source", "sources": []},
        {"id": "unknown-place", "trend": 99, "why": "x", "sources": ["https://a.example"]},
    ],
    "emerging": [
        {"name": "Seoul Autumn Pop-up", "area": "Seongsu", "trend": 85, "why": "Pop-up trending on TikTok",
         "sources": ["https://news.example/popup"], "until": "2099-12-31",
         "topic": {"title": "The autumn pop-up everyone visits in Seongsu", "angle": "What it is and how to visit",
                   "keywords": ["seongsu pop-up"], "hook": "Seen this pop-up?"}},
        {"name": "Ended Fest", "area": "Seoul", "trend": 95, "why": "over", "sources": ["https://news.example/f"],
         "until": "2020-01-01", "topic": {"title": "t", "angle": "a"}},
    ],
}


def test_trend_scan_keeps_only_sourced_current_items(env):
    env.responses["trends"] = TREND_SCAN
    data = trends_mod.scan("2026-W40")
    assert set(data["attractions"]) == {"ddp"}                              # 출처 없음·모르는 id 제외
    assert [e["name"] for e in data["emerging"]] == ["Seoul Autumn Pop-up"]  # 끝난 행사 제외
    assert env.calls[0][0] == "trends" and "Known places" in env.calls[0][1] and "- ddp:" in env.calls[0][1]
    assert trends_mod.latest()["week"] == "2026-W40"
    assert trends_mod.ensure_fresh()["week"] == "2026-W40" and len(env.calls) == 1   # 최근 스캔 있으면 다시 안 함


def test_korean_search_interest_raises_procedure_scores(env):
    # 네이버 검색 관심도 순위가 시술 주제 점수에 (2026-11-21) — 1위 = +0.4, 묵은 달은 무시
    from pipeline import naver_trends as nt
    today = date(2026, 11, 21)
    before = demand_mod.scores(today, "procedures")
    items = [{"key": "botox", "procedure": "botox", "index": 100, "rank": 1},
             {"key": "filler", "procedure": "filler", "index": 73, "rank": 2}]
    nt.store_dir().mkdir(parents=True, exist_ok=True)
    (nt.store_dir() / "2026-10.json").write_text(json.dumps({"month": "2026-10", "items": items, "fetched_at": "2026-11-21"}), encoding="utf-8")
    after = demand_mod.scores(today, "procedures")
    assert round(after["filler"]["score"] - before["filler"]["score"], 3) == round(0.4 * 0.73, 3) and after["filler"]["search_rank"] == 2
    assert "🔎 한국 검색 1위" in demand_mod.reason(after["botox"])
    assert demand_mod.scores(date(2027, 3, 1), "procedures")["botox"]["trend"] == 0   # 묵은 달


def test_trend_and_season_raise_attraction_scores(env):
    today = date(2026, 9, 28)
    before = demand_mod.scores(today, "attractions")
    assert before["ddp"]["trend"] == 0
    assert before["gyeongbokgung"]["season"] and not before["jjimjilbang"]["season"]   # 9~10월 궁 시즌, 찜질방 겨울
    assert before["jjimjilbang"]["score"] < before["gyeongbokgung"]["score"]
    winter = demand_mod.scores(date(2026, 12, 10), "attractions")
    assert winter["jjimjilbang"]["season"] and winter["jjimjilbang"]["score"] > before["jjimjilbang"]["score"]
    env.responses["trends"] = TREND_SCAN
    trends_mod.scan("2026-W40")
    after = demand_mod.scores(date.today(), "attractions")
    assert after["ddp"]["trend"] == 90 and after["ddp"]["score"] > before["ddp"]["score"]
    assert "🔥 트렌드 90" in demand_mod.reason(after["ddp"])
    block = demand_mod.prompt_block(demand_mod.all_scores())
    assert "Trending right now" in block and "Seoul Autumn Pop-up" in block


def test_trending_places_are_not_topic_candidates(env):
    """관광지만 다루는 글은 하지 않으므로 트렌드 장소·맛집은 주제 후보가 아니라 수요 정보로만 쓴다."""
    env.responses["trends"] = FOOD_SCAN
    trends_mod.scan("2026-W40")
    week = topics_mod.from_seed("2026-W40", 40)
    assert not any(t["seed_id"].startswith("trend-") for t in week["topics"])
    assert "Seoul Autumn Pop-up" in demand_mod.prompt_block(demand_mod.all_scores())  # 주제 조사 프롬프트에는 들어감


def test_seed_wave_bonus_follows_the_topic_after_filtering(env):
    week = topics_mod.from_seed("2026-W40", 40)
    seeds = {s["id"]: s for s in common.load_yaml("seed_topics.yaml")["topics"]}
    tables = demand_mod.all_scores()
    for t in week["topics"]:
        base = demand_mod.topic_score(t, tables)[0]
        expected = base + topics_mod.WAVE_BONUS.get(seeds[t["seed_id"]].get("wave", 9), 0)
        assert t["demand"]["score"] == round(expected, 3), t["seed_id"]


def test_seed_pinned_week_goes_first(env):
    # 운영자가 week 를 적은 seed 는 그 주에만 유형 쿼터 맨 앞 (2026-11-26: 보톡스 + 간판·전문의, 12-03: 리투오 → 2026-W50)
    pinned = [s["id"] for s in common.load_yaml("seed_topics.yaml")["topics"] if s.get("week") == "2026-W50"]
    assert set(pinned) == {"botox-in-korea", "checking-a-doctor", "re2o-explained"}
    week = topics_mod.from_seed("2026-W50", 8)
    ids = [t["seed_id"] for t in week["topics"]]
    assert set(pinned) <= set(ids) and set(ids[:len(pinned)]) == set(pinned)
    assert all("week" not in t and "📌 운영자 지정" in t["demand"]["reason"] for t in week["topics"] if t["seed_id"] in pinned)
    first = week["topics"][0]["demand"]["score"] - topics_mod.PIN_BONUS
    assert f"수요 {first:.2f}" in topics_mod.telegram_message("2026-W50", week["topics"])   # 지정 가산점은 표시에서 뺀다
    other = topics_mod.from_seed("2026-W51", 8)["topics"]
    assert not any("📌" in t["demand"]["reason"] for t in other)


def test_old_trend_scan_is_ignored(env):
    env.responses["trends"] = TREND_SCAN
    trends_mod.scan("2026-W40")
    assert trends_mod.latest(date.today() + timedelta(days=30)) is None


# ---- 맛집·카페 트렌드 / 병원 중심 코스 (스폰서) ----

FOOD_SCAN = {**TREND_SCAN, "food": [
    {"name": "Seongsu salt-bread cafes", "kind": "cafe_street", "area": "Seongsu", "attraction": "seongsu", "trend": 80,
     "why": "Viral on Instagram", "sources": ["https://news.example/saltbread"],
     "topic": {"title": "Seongsu's salt-bread cafe trend", "angle": "What it is and where the cafe streets are",
               "keywords": ["seongsu cafe"], "hook": "Why the lines in Seongsu?"}},
    {"name": "Dubai chewy cookie", "kind": "dessert", "area": "Seoul", "attraction": "", "trend": 70,
     "why": "Dessert trend", "sources": ["https://news.example/cookie"], "topic": None},
    {"name": "No source bistro", "kind": "restaurant", "area": "Hongdae", "attraction": "hongdae", "trend": 99, "sources": []},
]}


def test_food_trends_feed_places_prompts_and_topics(env):
    env.responses["trends"] = FOOD_SCAN
    data = trends_mod.scan("2026-W40")
    assert [f["name"] for f in data["food"]] == ["Seongsu salt-bread cafes", "Dubai chewy cookie"]   # 출처 없음 제외
    places = trends_mod.place_trends(data)
    assert places["seongsu"]["trend"] == 60 and "salt-bread" in places["seongsu"]["why"]            # 80 × 0.75
    assert demand_mod.scores(catalog_name="attractions")["seongsu"]["trend"] == 60
    block = attractions_mod.context({"title": "Seongsu-dong guide", "axis": "travel_guide", "keywords": ["seongsu"]})
    assert "TRENDING FOOD & CAFES" in block and "Seongsu salt-bread cafes" in block and "Dubai chewy cookie" in block
    assert "https://news.example/saltbread" in block
    assert "🍜 Seongsu salt-bread cafes" in trends_mod.summary(data)
    assert "unpaid editorial example" in common.read_prompt("_rules")


def test_sponsored_course_post_uses_clinic_zone(sponsored, tmp_path):
    write_sponsors(tmp_path, {**SPONSOR, "zone": "gangnam", "area": "Sinsa, Gangnam-gu"})
    draft_id = draft_mod.create_sponsored("glow", "3 days in Seoul around Glow Skin Clinic", "a route", course=True)
    blog_prompt = [p for stage, p in sponsored.calls if stage.startswith("write")][-1]
    assert "TRAVEL PLANNING DATA" in blog_prompt and "visitors treated at Glow Skin Clinic in Sinsa, Gangnam-gu" in blog_prompt
    assert "no perks, pickups, discounts" in blog_prompt
    first = [ln for ln in blog_prompt.split("\n") if ln.startswith("- ")]
    assert "COEX" in "".join(first[:4])                                     # 같은 권역(강남) 관광지 먼저
    assert common.load_draft(common.content_dir("drafts") / draft_id)["topic"]["course"] is True
    sponsored.calls.clear()
    draft_mod.create_sponsored("glow", "Rejuran at Glow Skin Clinic", "what to expect")
    assert all("TRAVEL PLANNING DATA" not in p for _, p in sponsored.calls)   # 일반 스폰서 글은 관광 데이터 없음


def test_sponsored_course_requires_zone(sponsored):
    with pytest.raises(sponsors_mod.SponsorError, match="zone"):
        draft_mod.create_sponsored("glow", "t", "a", course=True)
    with pytest.raises(ValueError, match="zone"):
        worker_mod.request_sponsored("glow", "t", "a", course=True)
    with pytest.raises(sponsors_mod.SponsorError, match="zone"):
        sponsors_mod.validate({**SPONSOR, "zone": "mars"})


# ---- 코스 주변 피부과 목록 (심평원 공공데이터) ----

clinics_mod = importlib.import_module("pipeline.clinics")


def _hira_item(name, lat, lng, url=""):
    return {"yadmNm": name, "clCdNm": "의원", "addr": f"서울 강남구 {name}", "sgguCdNm": "강남구", "emdongNm": "삼성동",
            "XPos": str(lng), "YPos": str(lat), "hospUrl": url}


def test_hira_fetch_reads_all_pages_sorted_by_distance(monkeypatch):
    pages = {1: {"totalCount": 600, "items": {"item": [_hira_item("먼피부과의원", 37.5150, 127.0595),
                                                        _hira_item("가까운피부과의원", 37.5117, 127.0596)]}},
             2: {"totalCount": 600, "items": {"item": _hira_item("중간피부과의원", 37.5130, 127.0595)}}}  # 1건이면 dict
    calls = []
    monkeypatch.setattr(clinics_mod, "_get", lambda params: calls.append(params) or pages[params["pageNo"]])
    rows = clinics_mod.fetch_near(37.5116, 127.0595, 700)
    assert [c["name"] for c in rows] == ["가까운피부과의원", "중간피부과의원", "먼피부과의원"]
    assert len(calls) == 2 and calls[0]["dgsbjtCd"] == "14" and calls[0]["radius"] == 700
    assert calls[0]["xPos"].startswith("127.0595") and calls[0]["yPos"].startswith("37.5116")
    assert rows[0]["district"] == "강남구 삼성동" and rows[0]["distance_m"] < rows[1]["distance_m"]


def _clinic_cache(env_tmp, clinics_list):
    common.save_json(common.content_dir() / "clinics" / "coex.json",
                     {"attraction": "coex", "fetched_at": "2026-09-28T00:00:00+00:00", "radius_m": 700, "source": "HIRA",
                      "clinics": clinics_list})


def _travel_post(env):
    env.responses["blog"] = blog("# Indoor Gangnam\n\nCOEX and Starfield Library are indoors [F1]. Results vary; ask a licensed doctor.\n\n"
                                 + DISCLOSURE)
    topic = {**TOPICS["topics"][0], "title": "Indoor Gangnam: COEX", "axis": "travel_guide", "keywords": ["coex"]}
    draft_id = draft_mod.create("2026-W40", 1, topic)
    return {"draft": common.load_draft(common.content_dir("drafts") / draft_id), "slug": "x", "date": "2026-10-01"}


def test_route_post_lists_every_nearby_clinic_with_advertiser_label(sponsored, tmp_path):
    write_sponsors(tmp_path, SPONSOR)
    near = [{"name": "가까운피부과의원", "type": "의원", "addr": "서울 강남구 A", "district": "강남구 삼성동", "url": "",
             "lat": 0, "lng": 0, "distance_m": 80},
            {"name": "글로우피부과의원", "type": "의원", "addr": "서울 강남구 B", "district": "강남구 삼성동",
             "url": "http://www.glow-clinic.example", "lat": 0, "lng": 0, "distance_m": 150},
            {"name": "먼피부과의원", "type": "병원", "addr": "서울 강남구 C", "district": "강남구 대치동",
             "url": "https://far.example", "lat": 0, "lng": 0, "distance_m": 690}]
    _clinic_cache(tmp_path, near)
    post = _travel_post(sponsored)
    cfg = {**common.load_yaml("site.yaml"), "domain": ""}
    out = site_mod.render_post(cfg, post)
    assert "Dermatology clinics near this route" in out and "all 3 clinics" in out
    assert out.index("가까운피부과의원") < out.index("글로우피부과의원") < out.index("먼피부과의원")   # 거리순 그대로
    assert out.count("Advertiser</span>") == 1 and "글로우피부과의원 <span class=\"badge\">Advertiser" in out
    # 사이트 주소가 있는 병원은 전부 똑같이 링크 (광고주도 같은 모양) — 고르지 않는다
    assert out.count(">website</a>") == 2 and 'href="https://far.example"' in out and 'href="http://www.glow-clinic.example"' in out
    assert "google.com/maps/search" in out and "Website links are the addresses listed in the same public data" in out
    orig = clinics_mod.settings
    clinics_mod.settings = lambda: {**orig(), "max_per_stop": 2}  # 표시 수를 줄여도 가까운 순으로 자르고 밝힌다
    try:
        assert "the 2 closest of 3" in site_mod.render_post(cfg, post)
    finally:
        clinics_mod.settings = orig


@pytest.mark.parametrize("raw,expected", [
    ("www.a-clinic.co.kr", "http://www.a-clinic.co.kr"), ("https://b.example/", "https://b.example/"),
    ("", ""), ("javascript:alert(1)", ""), ("not a url", ""),
])
def test_clinic_website_normalized(raw, expected):
    assert clinics_mod.website({"url": raw}) == expected


def test_clinic_list_links_tracked_and_reported_only_in_aggregate(env, tmp_path, monkeypatch):
    _clinic_cache(tmp_path, [
        {"name": "가까운피부과의원", "type": "의원", "addr": "A", "district": "강남구 삼성동", "url": "https://near.example",
         "lat": 0, "lng": 0, "distance_m": 80},
        {"name": "먼피부과의원", "type": "의원", "addr": "B", "district": "강남구 대치동", "url": "www.far.example",
         "lat": 0, "lng": 0, "distance_m": 600}])
    post = _travel_post(env)
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []

    def fake_request(method, path, body=None, query=None):
        made.append(body)
        return {"code": f"c{len(made)}", "url": f"https://go.example/c{len(made)}"}

    monkeypatch.setattr(tracker_mod, "_request", fake_request)
    links = site_mod.tracked_links([post])
    clinic = {k: v for k, v in links.items() if k.startswith("_clinic:")}
    assert [v["clinic"] for v in clinic.values()] == ["가까운피부과의원"]  # https 사이트만 추적 (http 는 바로 연결)
    assert all(v["kind"] == "clinic" and v["attraction"] == "coex" for v in clinic.values())
    html_out = site_mod.render_post({**common.load_yaml("site.yaml"), "domain": ""}, post,
                                    clinic_urls={k.rsplit(":", 1)[1]: v["url"] for k, v in clinic.items()})
    assert 'href="https://go.example/c' in html_out and 'href="http://www.far.example"' in html_out
    code = next(iter(clinic.values()))["code"]
    rows = analytics_mod.enrich([{"day": "2026-10-05", "code": code, "source": "blog", "country": "US", "is_bot": 0,
                                  "clicks": 7, "unique_visitors": 5}], links, analytics_mod.load_catalog("procedures"))
    assert rows[0]["kind"] == "clinic" and rows[0]["attractions"] == "coex"
    assert "가까운피부과의원" not in json.dumps(rows, ensure_ascii=False)  # 리포트·CSV 행에 병원명 없음 (합산만)
    result = analytics_mod.analyze(rows, links, analytics_mod.load_catalog("procedures"), date(2026, 10, 31))
    assert result["kinds"]["clinic"] == 7 and result["posts"]["clinic"] == 1  # 병원 수가 아니라 글 수로 센다


def test_no_clinic_list_in_sponsored_or_non_travel_posts(sponsored, tmp_path):
    _clinic_cache(tmp_path, [{"name": "가까운피부과의원", "type": "의원", "addr": "a", "district": "d", "url": "",
                              "lat": 0, "lng": 0, "distance_m": 80}])
    cfg = {**common.load_yaml("site.yaml"), "domain": ""}
    sp = {"draft": common.load_draft(common.content_dir("drafts") / make_sponsored(sponsored)), "slug": "s", "date": "2026-10-01"}
    sp["draft"]["blog"]["markdown"] += " Near COEX."
    assert "near this route" not in site_mod.render_post(cfg, sp)
    neutral = {"draft": {**sp["draft"], "sponsor": None, "content_type": "procedure"}, "slug": "n", "date": "2026-10-01"}
    assert "near this route" not in site_mod.render_post(cfg, neutral)
    assert "Do not name or recommend any clinic" in attractions_mod.context({"title": "COEX", "axis": "travel_guide"})


# ---- 등록 기관 공식 채널 (2026-11-30, pipeline/clinic_contacts.py — 표시 규칙은 tests/test_clinic_contacts.py) ----

contacts_mod = importlib.import_module("pipeline.clinic_contacts")


def _registered(name_ko="글로우피부과의원", addr="서울 강남구 B", name_en="Glow Skin Clinic", no="M-2024-01-08-0001",
                region="Seoul", district="Gangnam-gu", channels=None):
    cid = clinics_mod.clinic_id({"name": name_ko, "addr": addr})
    return {"no": no, "name_en": name_en, "name_ko": name_ko, "type": "Clinic", "region": region, "district": district,
            "address": "1, Teheran-ro, Gangnam-gu, Seoul", "addr_ko": addr, "basis": ["dermatology"], "hira_id": cid,
            "website": "https://glow.example",
            "channels": channels or [
                {"type": "naver_booking", "url": "https://booking.naver.com/booking/13/bizes/1", "role": "booking"},
                {"type": "kakao", "url": "https://pf.kakao.com/_glow", "role": "booking"},
                {"type": "whatsapp", "url": "https://wa.me/8221234567", "role": "consult"}]}


def _public(*entries):
    return {"list": list(entries), "by_hira": {e["hira_id"]: e for e in entries}, "as_of": "10. 2026"}


def test_route_list_registry_channels_only_when_switched_on(env, tmp_path, monkeypatch):
    _clinic_cache(tmp_path, [
        {"name": "가까운피부과의원", "type": "의원", "addr": "서울 강남구 A", "district": "강남구 삼성동", "url": "",
         "lat": 0, "lng": 0, "distance_m": 80},
        {"name": "글로우피부과의원", "type": "의원", "addr": "서울 강남구 B", "district": "강남구 삼성동", "url": "",
         "lat": 0, "lng": 0, "distance_m": 150}])
    post = _travel_post(env)
    monkeypatch.setattr(contacts_mod, "public", lambda: _public(_registered()))
    cfg = {**common.load_yaml("site.yaml"), "domain": "", "clinic_contacts": False}
    off = site_mod.render_post(cfg, post)                                  # 기본(꺼짐): 지금 화면 그대로
    assert "Listed in the official registry" not in off and "Naver Map" not in off and "data-geo-ad" not in off
    assert "/cdn-cgi/trace" not in off and ">map</a>" in off
    on = site_mod.render_post({**cfg, "clinic_contacts": True}, post,
                              contact_urls={"M-2024-01-08-0001:kakao": "https://go.example/k1?s=blog"})
    start = on.index("<li>글로우피부과의원")
    row = on[start:on.index("</li>", start)]
    assert '(Glow Skin Clinic) <span class="reg">Listed in the official registry</span>' in row
    assert '<p class="contacts" data-geo-ad hidden>Glow Skin Clinic: ' in row               # 한국 방문자에게는 숨김
    assert row.index("Naver booking") < row.index("KakaoTalk") < row.index("WhatsApp")      # 예약 → 상담
    assert "(booking)" in row and "(consultation)" in row and 'aria-label="Glow Skin Clinic: KakaoTalk"' in row
    assert 'data-i="K" aria-label="Glow Skin Clinic: KakaoTalk">KakaoTalk</a>' in row        # 종류 표시 (글자 이름은 그대로)
    assert '.contacts a[data-i="K"]::before{background:#fee500' in on
    assert 'href="https://go.example/k1?s=blog"' in row and 'href="https://wa.me/8221234567"' in row
    near = on[on.index("<li>가까운피부과의원"):start]
    assert "contacts" not in near and "Listed in" not in near                               # 등록 기관만
    assert on.index("<li>가까운피부과의원") < start                                          # 순서(거리순) 그대로
    assert on.count(">Naver Map</a>") == 2 and on.count(">Google Maps</a>") == 2              # 지도는 모든 병원에
    assert "We do not book, arrange or receive any information" in on and 'href="/clinics/"' in on
    assert "/cdn-cgi/trace" in on and '["KR"]' in on
    monkeypatch.setattr(contacts_mod, "public", lambda: _public())                       # 켰지만 검증 통과 기관이 없으면
    empty = site_mod.render_post({**cfg, "clinic_contacts": True}, post)
    assert 'href="/clinics/"' not in empty and "data-geo-ad" not in empty and "Listed in the official registry</span>" not in empty


def test_clinics_page_alphabetical_filterable_without_ratings(env, monkeypatch):
    beta = _registered(name_ko="", name_en="Beta Clinic", no="M-2", channels=[
        {"type": "tel", "url": "tel:+8221112222", "label": "+82 2-111-2222", "role": "phone"},
        {"type": "email", "url": "mailto:intl@beta.example", "label": "email", "role": "phone"}])
    alpha = _registered(name_ko="알파피부과의원", addr="부산 해운대구 C", name_en="Alpha Derm", no="M-1", region="Busan",
                        district="Haeundae-gu")
    data = _public(alpha, beta)
    monkeypatch.setattr(contacts_mod, "public", lambda: data)
    cfg = {**common.load_yaml("site.yaml"), "domain": "example.com", "clinic_contacts": True}
    out = site_mod.render_clinics_page(cfg, data)
    assert out.index("<strong>Alpha Derm") < out.index("<strong>Beta Clinic")              # 영문 A–Z 그대로
    assert '<form class="cfilter" id="cf" hidden>' in out and '<option value="busan">Busan</option>' in out
    assert 'data-r="busan" data-d="haeundaegu"' in out and '<span lang="ko">알파피부과의원</span>' in out
    assert 'data-l="A"' in out and '<button type="button" data-l="B" aria-pressed="false">B</button>' in out  # 첫 글자로 거르기
    assert site_mod.naver_map_url("알파피부과의원", "부산 해운대구 C") in out
    assert site_mod.naver_map_url("가나의원", "경기도 성남시 분당구 판교역로 1, 3층 (백현동)").endswith(
        urllib.parse.quote("가나의원 성남시 분당구"))                                       # 층·건물명 없이 상호 + 시·군·구
    assert 'href="tel:+8221112222" rel="nofollow noopener" data-i="☎" aria-label' in out   # 전화는 추적기·새 창 없이
    assert "(international desk)" in out and "Contact links are not shown to visitors in Korea" in out
    assert "ItemList" in out and "aggregateRating" not in out and '"Review"' not in out
    assert site_mod.registry_month("10. 2026") == "October 2026" and site_mod.registry_month("") == "-"
    assert "<p>Every clinic in" in out and "so far" not in out
    part = site_mod.render_clinics_page(cfg, {**data, "eligible": 5})                      # 검증 통과 층만 나오는 동안
    assert "<p>Every clinic" not in part and "2 of 5 so far" in part
    assert "/cdn-cgi/trace" in out and "We do not book, arrange or receive any information" in out
    assert f"{site_mod.CLINICS_PATH}" in site_mod.render_sitemap(cfg, [])
    assert "/clinics/" not in site_mod.render_sitemap({**cfg, "clinic_contacts": False}, [])
    assert "## Clinic registry" in site_mod.render_llms_txt(cfg, [])
    assert "## Clinic registry" not in site_mod.render_llms_txt({**cfg, "clinic_contacts": False}, [])


def test_clinic_doctor_counts_shown_only_when_switched_on(env, tmp_path, monkeypatch):
    assert clinics_mod.doctor_counts({"mdeptSdrCnt": "1", "mdeptGdrCnt": "2"}) == {"doctors": 3, "specialists": 1}
    assert clinics_mod.doctor_counts({"mdeptSdrCnt": 0, "mdeptGdrCnt": 0}) is None           # 0명은 값이 없는 것으로
    assert clinics_mod.doctor_counts({"mdeptSdrCnt": "x"}) is None
    assert site_mod.doctors_text({"doctors": 1, "specialists": 0}) == "1 doctor (0 specialists)"
    _clinic_cache(tmp_path, [{"name": "가까운피부과의원", "type": "의원", "addr": "A", "district": "강남구 삼성동", "url": "",
                              "lat": 0, "lng": 0, "distance_m": 80, "doctors": {"doctors": 2, "specialists": 1}}])
    post = _travel_post(env)
    cfg = {**common.load_yaml("site.yaml"), "domain": "", "clinic_contacts": False}
    assert "2 doctors" not in site_mod.render_post({**cfg, "clinic_doctors": False}, post)
    out = site_mod.render_post({**cfg, "clinic_doctors": True}, post)
    assert "2 doctors (1 specialist) · 80 m" in out and "not only dermatology" in out
    assert "board-certified" in site_mod.render_policies({**cfg, "clinic_doctors": True}, [])
    assert "board-certified" not in site_mod.render_policies({**cfg, "clinic_doctors": False}, [])
    alpha = {**_registered(), "doctors": {"doctors": 3, "specialists": 2}}
    data = {**_public(alpha), "hira_as_of": "2026-12-23"}
    on = site_mod.render_clinics_page({**cfg, "clinic_doctors": True}, data)
    assert "3 doctors (2 specialists)" in on and "Doctor numbers as of 2026-12-23" in on
    assert "3 doctors" not in site_mod.render_clinics_page({**cfg, "clinic_doctors": False}, data)
    _clinic_cache(tmp_path, [])                                                             # 0곳 정류장은 내지 않는다
    assert "near this route" not in site_mod.render_post(cfg, post)


def test_clinic_refresh_keeps_old_list_when_new_one_collapses(env, monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_KEY", "k")
    path = common.content_dir() / "clinics" / "coex.json"
    old = [{"name": f"의원{i}", "addr": str(i), "distance_m": i} for i in range(10)]
    common.save_json(path, {"attraction": "coex", "fetched_at": "2026-01-01T00:00:00+00:00", "radius_m": 700,
                            "source": "HIRA", "clinics": old})
    monkeypatch.setattr(clinics_mod, "fetch_near", lambda lat, lng, r: [])
    with pytest.raises(clinics_mod.ClinicDataError, match="coex 10곳 → 0곳"):            # 2026-12-14: 0곳으로 덮어썼다
        clinics_mod.refresh()
    assert len(common.load_json(path)["clinics"]) == 10                                    # 지난 목록 그대로
    monkeypatch.setattr(clinics_mod, "fetch_near", lambda lat, lng, r: old[:8])
    clinics_mod.refresh(force=True)
    assert len(common.load_json(path)["clinics"]) == 8                                     # 조금 줄어든 건 그대로 저장

    class Resp:
        def __init__(self, raw):
            self.raw = raw

        def read(self):
            return self.raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(clinics_mod.urllib.request, "urlopen", lambda *a, **k: Resp(b'{"resultCode": "22"}'))
    with pytest.raises(clinics_mod.ClinicDataError, match="응답 형식"):                      # 한도 초과 응답을 0건으로 읽지 않는다
        clinics_mod._get({})


def test_contact_links_tracked_by_channel_type_only(env, monkeypatch):
    entry = _registered(channels=[{"type": "kakao", "url": "https://pf.kakao.com/_glow", "role": "booking"},
                                  {"type": "tel", "url": "tel:+8221112222", "label": "+82 2-111-2222", "role": "phone"},
                                  {"type": "email", "url": "mailto:intl@glow.example", "label": "email", "role": "phone"}])
    monkeypatch.setattr(contacts_mod, "public", lambda: _public(entry))
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []

    def fake_request(method, path, body=None, query=None):
        made.append(body)
        return {"code": f"c{len(made)}", "url": f"https://go.example/c{len(made)}"}

    monkeypatch.setattr(tracker_mod, "_request", fake_request)
    assert not any(k.startswith("_contact:") for k in site_mod.tracked_links([], {"clinic_contacts": False}))
    links = site_mod.tracked_links([], {"clinic_contacts": True})
    contact = {k: v for k, v in links.items() if k.startswith("_contact:")}
    assert list(contact) == ["_contact:M-2024-01-08-0001:kakao"]                           # tel·mailto 는 바로 연결
    assert contact["_contact:M-2024-01-08-0001:kakao"]["kind"] == "clinic_contact"
    assert "Glow" not in json.dumps(contact) and all("Glow" not in b["label"] for b in made)   # 병원 이름 없음
    site_mod.tracked_links([], {"clinic_contacts": True})
    assert len(made) == 1                                                                   # 같은 주소면 다시 안 만든다
    entry["channels"][0]["url"] = "https://pf.kakao.com/_glow2"
    site_mod.tracked_links([], {"clinic_contacts": True})
    assert len(made) == 2 and made[-1]["target_url"] == "https://pf.kakao.com/_glow2"       # 채널이 바뀌면 새 링크
    links = site_mod.load_tracked_links()
    raw = [{"day": "2026-12-05", "code": "c2", "source": "blog", "country": "US", "is_bot": 0, "clicks": 3, "unique_visitors": 2}]
    rows = analytics_mod.enrich(raw, links, analytics_mod.load_catalog("procedures"))
    assert rows[0]["kind"] == "clinic_contact" and rows[0]["channel"] == "kakao"
    result = analytics_mod.analyze(rows, links, analytics_mod.load_catalog("procedures"), date(2026, 12, 31))
    assert result["by_channel"] == [("kakao", 3)]
    assert "연락 채널 종류별" in analytics_mod.render(result, date(2026, 12, 1), date(2026, 12, 31))
    assert analytics_mod.clinic_clicks(raw, links) == []                                    # 병원별 영업 자료에 안 들어간다


def test_clinic_refresh_needs_key_and_skips_fresh_cache(env, monkeypatch, tmp_path):
    monkeypatch.delenv("DATA_GO_KR_KEY", raising=False)
    assert clinics_mod.main(["refresh"]) == 0                        # 키 없으면 조용히
    monkeypatch.setenv("DATA_GO_KR_KEY", "k")
    calls = []
    monkeypatch.setattr(clinics_mod, "fetch_near", lambda lat, lng, r: calls.append((lat, lng)) or [])
    done = clinics_mod.refresh()
    assert "coex" in done and "jeju" not in done and len(calls) == len(done)
    assert clinics_mod.refresh() == {}                                # 30일 안이면 다시 안 부름


# ---- 코스 광고 카드 (중립 여행 글, 조용한 광고) ----

ROUTE_AD = {**SPONSOR, "zone": "gangnam", "area": "Sinsa, Gangnam-gu",
            "route_ad": {"tagline": "English-speaking dermatology clinic in Sinsa", "confirmed": "2026-09-01"}}


def test_route_ad_card_is_small_labeled_and_geo_hidden(sponsored, tmp_path, monkeypatch):
    write_sponsors(tmp_path, ROUTE_AD)
    post = _travel_post(sponsored)                                             # COEX = gangnam
    cfg = {**common.load_yaml("site.yaml"), "domain": ""}
    out = site_mod.render_post(cfg, post, ad_url="https://go.example/ad1?s=blog")
    card = out[out.index('<aside class="adcard"'):out.index("</aside>", out.index('<aside class="adcard"'))]
    assert "data-geo-ad hidden" in card and "Ad · Sponsored" in card and "Glow Skin Clinic" in card
    assert 'href="https://go.example/ad1?s=blog" rel="sponsored noopener"' in card and "Not a recommendation" in card
    assert "/cdn-cgi/trace" in out and '["KR"]' in out
    assert out.index('<aside class="adcard"') > out.index("Starfield Library are indoors")   # 본문 뒤
    other_zone = {**post, "draft": {**post["draft"], "blog": {**post["draft"]["blog"], "title": "Hongdae",
                                                                 "markdown": "Hongdae walk [F1]."}}}
    assert '<aside class="adcard"' not in site_mod.render_post(cfg, other_zone)       # 권역이 다르면 없음
    sp = {"draft": common.load_draft(common.content_dir("drafts") / make_sponsored(sponsored)), "slug": "s", "date": "2026-10-01"}
    assert site_mod.route_ad_sponsor(sp) is None                                       # 스폰서 글에는 없음


def test_route_ad_needs_confirmation_and_clean_tagline():
    with pytest.raises(sponsors_mod.SponsorError, match="confirmed"):
        sponsors_mod.validate({**ROUTE_AD, "route_ad": {"tagline": "x"}})
    with pytest.raises(sponsors_mod.SponsorError, match="금지 표현"):
        sponsors_mod.validate({**ROUTE_AD, "route_ad": {"tagline": "The best clinic near COEX", "confirmed": "2026-09-01"}})
    with pytest.raises(sponsors_mod.SponsorError, match="zone"):
        sponsors_mod.validate({k: v for k, v in ROUTE_AD.items() if k != "zone"})
    v = sponsors_mod.validate({**ROUTE_AD, "route_ad": {"tagline": "ok", "confirmed": date(2026, 9, 1)}})
    assert v["route_ad"]["confirmed"] == "2026-09-01"                                  # JSON 저장 가능


def test_route_ad_tracked_link_and_expired_contract(site_env, tmp_path, monkeypatch):
    write_sponsors(tmp_path, ROUTE_AD)
    monkeypatch.setenv("SKIN_SPONSORS_FILE", str(tmp_path / "sponsors.yaml"))
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []

    def fake(m, p, body=None, query=None):
        if p == "/api/export":
            return {"rows": []}
        made.append(body)
        return {"code": f"c{len(made)}", "url": f"https://go.example/c{len(made)}"}
    monkeypatch.setattr(tracker_mod, "_request", fake)
    post = _travel_post(site_env)
    links = site_mod.tracked_links([post])
    key = site_mod.route_ad_key(post["draft"]["id"], "glow")
    assert links[key]["placement"] == "route_ad" and links[key]["sponsor_id"] == "glow"
    assert any(b["sponsor_id"] == "glow" and b["label"].startswith("route ad:") for b in made)
    assert analytics_mod.published_counts(links, date(2099, 1, 1))["sponsor"] == 0    # 광고 자리는 글 수에 안 셈
    write_sponsors(tmp_path, {**ROUTE_AD, "contract": {"type": "monthly", "start": "2020-01-01", "end": "2020-12-31"}})
    assert site_mod.route_ad_sponsor(post) is None                                     # 계약 끝나면 자동으로 빠짐


def test_route_ad_one_advertiser_per_post_and_assignment_is_stable(sponsored, tmp_path):
    write_sponsors(tmp_path, ROUTE_AD)
    post = _travel_post(sponsored)
    assert site_mod.route_ad_sponsor(post)["id"] == "glow"
    shine = {**ROUTE_AD, "id": "shine", "name_en": "Shine Skin Clinic", "name_ko": "샤인피부과의원",
             "official_url": "https://www.shine.example"}
    write_sponsors(tmp_path, ROUTE_AD, shine)
    assert site_mod.route_ad_sponsor(post)["id"] == "glow"                  # 새 광고주가 와도 기존 글은 그대로
    other = {**post, "draft": {**post["draft"], "id": "2026-W40-09-coex-2"}}
    assert site_mod.route_ad_sponsor(other)["id"] == "shine"                # 새 글은 배정 적은 광고주에게
    html_out = site_mod.render_post({**common.load_yaml("site.yaml"), "domain": ""}, post)
    assert html_out.count('<aside class="adcard"') == 1                     # 글 하나에 광고 카드 하나
    write_sponsors(tmp_path, shine)                                         # glow 계약 종료 → 그 글은 다음 광고주로
    assert site_mod.route_ad_sponsor(post)["id"] == "shine"


def test_route_ad_zone_exclusive(sponsored, tmp_path):
    exclusive = {**ROUTE_AD, "route_ad": {**ROUTE_AD["route_ad"], "exclusive": True}}
    shine = {**ROUTE_AD, "id": "shine", "name_en": "Shine Skin Clinic", "name_ko": "샤인피부과의원",
             "official_url": "https://www.shine.example"}
    write_sponsors(tmp_path, exclusive, shine)
    with pytest.raises(sponsors_mod.SponsorError, match="독점"):
        sponsors_mod.load()
    later = {**shine, "contract": {"type": "monthly", "start": "2100-01-01", "end": "2100-12-31"}}
    write_sponsors(tmp_path, exclusive, later)                              # 기간이 안 겹치면 가능
    assert set(sponsors_mod.load()) == {"glow", "shine"}
    post = _travel_post(sponsored)
    assert site_mod.route_ad_sponsor(post)["id"] == "glow"


def test_trend_scan_survives_malformed_model_output(env):
    env.responses["trends"] = {
        "attractions": ["ddp", {"id": ["x"], "trend": 50, "sources": "https://a.example"},
                       {"id": "ddp", "trend": "90", "why": "ok", "sources": "https://s.example"}],
        "emerging": [{"name": "Pop-up", "sources": ["https://p.example"], "topic": "just a string"},
                     {"name": "Fest", "trend": 70, "sources": ["https://f.example"], "until": "not-a-date",
                      "topic": {"title": "Fest guide", "angle": "a", "keywords": "x"}}],
        "food": [{"name": "Cookie", "kind": ["dessert"], "attraction": ["seongsu"], "trend": 60, "sources": ["https://c.example"]}],
    }
    data = trends_mod.scan("2026-W40")
    assert data["attractions"]["ddp"]["trend"] == 90 and data["attractions"]["ddp"]["sources"] == ["https://s.example"]
    assert [e["name"] for e in data["emerging"]] == ["Fest"] and data["emerging"][0]["topic"]["keywords"] == []
    assert data["food"][0]["kind"] == "dish" and data["food"][0]["attraction"] == ""


# ---- 04 영상 렌더링 ----

render_mod = importlib.import_module("pipeline.04_render_video")


def test_ass_and_srt_timings():
    timeline = [{"start": 0, "end": 2.5, "voice": "Hello there.", "caption": "Hello {bold}"},
                {"start": 2.75, "end": 61.2, "voice": "Second.", "caption": "Second"}]
    ass = render_mod.build_ass(timeline, 61.45, "Sponsored by Glow Skin Clinic · Advertisement · AI-generated content", "skinboundkorea.com")
    assert "Dialogue: 0,0:00:00.00,0:00:02.50,Caption,,0,0,0,,Hello (bold)" in ass            # ASS 태그 무력화
    assert "0:01:01.20" in ass and ",Disclosure,,0,0,0,,Sponsored by Glow Skin Clinic" in ass
    srt = render_mod.build_srt(timeline)
    assert "00:00:02,750 --> 00:01:01,200\nSecond." in srt


def test_render_moves_to_rendered_with_outputs(env, monkeypatch):
    monkeypatch.setattr(render_mod, "render_format", lambda: "video")
    monkeypatch.setattr(render_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(render_mod, "duration", lambda path: 2.0)
    cmds = []
    monkeypatch.setattr(render_mod, "_run", lambda cmd: cmds.append(cmd) or "")

    def fake_run_in(cwd, cmd):
        cmds.append(cmd)
        (cwd / "video.mp4").write_bytes(b"mp4")
        return ""
    monkeypatch.setattr(render_mod, "_run_in", fake_run_in)
    render_mod.set_tts(lambda text, voice: b"mp3")
    try:
        draft_id = make_draft(env)
        review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
        _approve(env, draft_id)
        monkeypatch.setenv("GEMINI_API_KEY", "k")
        assert render_mod.main([]) == 0
    finally:
        render_mod.set_tts(None)
    out = common.content_dir("rendered") / draft_id
    assert (out / "video.mp4").exists() and (out / "captions.srt").exists() and not (out / "render").exists()
    meta = common.load_json(out / "render.json")
    assert meta["timeline"][0]["start"] == 0 and meta["voice"] == common.load_yaml("voice.yaml")["voice"]
    assert "AI-generated content" in (out / "captions.ass").read_text(encoding="utf-8")
    assert any("ass=captions.ass" in c for c in cmds[-1]) and "1080x1920" in " ".join(cmds[-1])
    assert common.load_json(out / "history.json")[-1] == {**common.load_json(out / "history.json")[-1], "from": "approved", "to": "rendered"}
    assert not list(common.draft_dirs("approved"))


@pytest.mark.parametrize("audio,mime,rate,fmt,tempo", [
    (b"RIFF....WAVEfmt ", "audio/wav", 1.0, False, False),                 # WAV 는 헤더대로
    (b"\x00\x01" * 10, "audio/l16; rate=24000; channels=1", 1.0, True, False),  # 원시 PCM 은 형식을 알려 준다
    (b"\x00\x01" * 10, "audio/l16; rate=24000", 1.1, True, True),          # 속도 조절은 atempo
])
def test_gemini_tts_converts_to_mp3(monkeypatch, audio, mime, rate, fmt, tempo):
    seen = {}
    monkeypatch.setattr(llm, "speech", lambda stage, text, voice: seen.update(stage=stage, voice=voice) or (audio, mime))

    def fake_run(cmd):
        seen["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"ID3mp3")
        return ""

    monkeypatch.setattr(render_mod, "_run", fake_run)
    assert render_mod._gemini_tts("Hello.", {"provider": "gemini", "voice": "Kore", "speaking_rate": rate}) == b"ID3mp3"
    assert seen["stage"] == "tts" and seen["voice"] == "Kore"
    assert ("s16le" in seen["cmd"]) == fmt and ("24000" in seen["cmd"]) == fmt
    assert any(c.startswith("atempo=") for c in seen["cmd"]) == tempo


def test_tts_uses_gemini_key_and_kore_voice(monkeypatch):
    voice = common.load_yaml("voice.yaml")
    assert voice["provider"] == "gemini" and voice["voice"] == "Kore"
    assert llm.stage_config("tts")["provider"] == "gemini" and llm.stage_config("tts")["audio"]
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GOOGLE_TTS_API_KEY", raising=False)
    assert render_mod.tts_configured()  # 별도 TTS 키 없이 Gemini 키로


def test_subtitles_highlight_the_spoken_word():
    t = {"start": 0.0, "end": 4.0, "voice": "Sunscreen right after the session helps.", "caption": "Sunscreen"}
    ev = render_mod.word_events(t)
    assert len(ev) == 6 and ev[0].startswith("Dialogue: 0,0:00:00.00,") and ",Sub," in ev[0]
    assert "{\\c&H00D7FF&}Sunscreen{\\c&HFFFFFF&} right after the" in ev[0]          # 4단어씩, 읽는 단어 강조
    assert ev[4].endswith("{\\c&H00D7FF&}session{\\c&HFFFFFF&} helps.") and "0:00:04.00" in ev[-1]
    assert "Style: Sub," in render_mod.build_ass([t], 4.0, "AI-generated content", "x.com")


def test_compose_fills_gaps_with_brand_color_and_mixes_music(tmp_path):
    clip = tmp_path / "a.mp4"
    cmd = render_mod.compose_cmd([(clip, 2.5), (None, 2.0)], tmp_path / "m.mp3", 4.5)
    joined = " ".join(cmd)
    assert str(clip) in cmd and "color=c=0x0b6e4f:s=1080x1920" in joined
    assert "zoompan" not in joined and "scale=w='trunc" not in joined                # 움직이는 클립에 확대 없음 (떨림)
    assert "amix=inputs=2" in joined and f"volume={render_mod.MUSIC_VOLUME}" in joined
    assert "-map" in cmd and "[a]" in cmd
    assert "amix" not in " ".join(render_mod.compose_cmd([(clip, 2.0)], None, 2.0))


broll_mod = importlib.import_module("pipeline.broll")


def test_broll_claude_picks_clips_and_falls_back_without_it(env, monkeypatch, tmp_path):
    from PIL import Image
    monkeypatch.setattr(broll_mod, "_thumb", lambda c, work: Image.new("RGB", broll_mod.THUMB, (90, 90, 90)))
    lines = [{"voice": "Use sunscreen.", "visual": "hands applying sunscreen"}, {"voice": "Walk in shade.", "visual": "park"}]
    pools = [[{"id": f"px:{i}", "source": "pixabay"} for i in range(3)], [{"id": "px:9", "source": "pixabay"}]]
    env.responses["pick_visuals"] = {"lines": [{"n": 1, "picks": [2, 0]}, {"n": 2, "picks": []}]}
    chosen = broll_mod.choose(lines, pools, [2, 1], tmp_path)
    assert [c["id"] for c in chosen[0]] == ["px:2", "px:0"] and chosen[1] == []     # 맞는 게 없으면 비움 → 앞 클립·브랜드 색
    stage, prompt = env.calls[-1]
    assert stage == "pick_visuals" and "line01_candidates.jpg" in prompt and "Never pick" in prompt
    assert (tmp_path / "line01_candidates.jpg").exists()

    def limited(stage, cfg, system, prompt):
        raise llm.RateLimited("Claude 사용량 한도")
    llm.set_backend(limited)
    assert [c["id"] for c in broll_mod.choose(lines, pools, [2, 1], tmp_path)[0]] == ["px:0", "px:1"]  # 렌더링은 계속


def test_broll_uses_own_library_and_skips_people_tags(env, monkeypatch):
    folder = broll_mod.library_dir() / "autumn-leaves"
    folder.mkdir(parents=True)
    (folder / "walk.mp4").write_bytes(b"x")
    line = {"voice": "x", "visual": "falling autumn leaves in a park", "stock_query": "autumn leaves"}
    assert [c["id"] for c in broll_mod.library_candidates(line)] == ["lib:autumn-leaves/walk.mp4"]
    assert broll_mod.library_candidates({"voice": "x", "visual": "sunscreen"}) == []
    monkeypatch.setenv("PIXABAY_API_KEY", "k")
    broll_mod._pixabay_cache["autumn leaves"] = [
        {"id": 1, "tags": "woman, autumn", "duration": 10, "videos": {}},
        {"id": 2, "tags": "leaves, autumn", "duration": 10, "pageURL": "p", "user": "u",
         "videos": {"large": {"url": "https://cdn.example/2.mp4"}, "tiny": {"thumbnail": "https://cdn.example/2.jpg"}}}]
    try:
        assert [c["id"] for c in broll_mod.candidates(line, set())] == ["lib:autumn-leaves/walk.mp4", "px:2"]
        assert broll_mod.query_for({"visual": "Hand squeezing sunscreen onto a palm"}) == "Hand squeezing sunscreen onto palm"
    finally:
        broll_mod._pixabay_cache.clear()


def test_video_quota_two_per_week_by_demand(env, monkeypatch):
    monkeypatch.setattr(render_mod, "render_format", lambda: "video")
    now = datetime(2026, 10, 7, 12, tzinfo=timezone.utc)

    def approved(name, score, days_ago):
        p = common.content_dir("approved") / name
        common.save_json(p / "draft.json", {"id": name, "topic": {"demand": {"score": score}}})
        common.save_json(p / "history.json", [{"at": (now - timedelta(days=days_ago)).isoformat(), "from": "drafts", "to": "approved"}])
    approved("a-low", 0.2, 1)
    approved("b-high", 0.9, 2)
    approved("c-mid", 0.5, 0)
    approved("d-old", 1.0, 10)                                                       # 일주일 지난 글은 블로그로만
    assert [p.name for p in render_mod.pending(now=now)] == ["b-high", "c-mid"]
    done = common.content_dir("rendered") / "z"
    common.save_json(done / "draft.json", {"id": "z"})
    common.save_json(done / "history.json", [{"at": now.isoformat(), "from": "approved", "to": "rendered"}])
    assert render_mod.videos_this_week(now) == 1 and [p.name for p in render_mod.pending(now=now)] == ["b-high"]


def test_claude_cli_copies_attached_files(monkeypatch, tmp_path):
    img = tmp_path / "sheet.jpg"
    img.write_bytes(b"jpg")
    seen = {}

    def fake_run(cmd, **kw):
        seen["files"] = sorted(p.name for p in Path(kw["cwd"]).iterdir())
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "{}", "modelUsage": {}}), stderr="")
    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    llm._claude_cli("pick_visuals", {"provider": "claude_cli", "tools": ["Read"], "files": [str(img)]}, None, "look")
    assert seen["files"] == ["sheet.jpg"] and seen["cmd"][seen["cmd"].index("--tools") + 1] == "Read"


def test_render_is_silent_without_tts_key(env, monkeypatch, capsys):
    monkeypatch.setattr(render_mod, "render_format", lambda: "video")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert render_mod.main([]) == 0 and capsys.readouterr().out == ""


# ---- 사진 넘기기형 (carousel) ----

carousel_mod = importlib.import_module("pipeline.carousel")


def test_carousel_slides_use_only_the_reviewed_script():
    draft = {"id": "x", "topic": {"title": "t"},
             "facts": [{"id": "F1", "url": "https://www.ncbi.nlm.nih.gov/a", "kind": "mechanism"},
                       {"id": "F2", "url": "https://clinic-a.example/p", "kind": "practice"},
                       {"id": "F3", "url": "https://visitseoul.net/b", "kind": "travel"}],
             "shortform": {"title": "Title", "hook": "Hook?", "lines": [
                 {"voice": "Lasers target pigment.", "caption": "How it works", "fact_ids": ["F1", "F3"]},
                 {"voice": "Most clinics start with a consultation.", "caption": "First visit", "fact_ids": ["F2"]},
                 {"voice": "Follow or save this for more.", "caption": "Follow"}]}}
    s = carousel_mod.slides(draft)
    assert [x["kind"] for x in s] == ["cover", "point", "point", "end"]          # 팔로우 줄은 마지막 슬라이드가 대신
    assert s[0]["headline"] == "Hook?" and s[1]["body"] == "Lasers target pigment."
    assert s[1]["sources"] == ["ncbi.nlm.nih.gov", "visitseoul.net"]
    assert s[2]["sources"] == ["clinic websites"]                                # 병원 주소는 슬라이드에도 없다
    assert "licensed doctor" in s[-1]["body"]                                    # 대본에 의사 상담이 없으면 마지막에
    draft["shortform"]["lines"][0]["voice"] += " Always check with a licensed doctor."
    assert "doctor" not in carousel_mod.slides(draft)[-1]["body"]                # 있으면 반복하지 않는다


def test_cover_photo_query_skips_procedure_keywords():
    draft = {"topic": {"keywords": ["laser treatment korea", "pico toning", "seoul autumn foliage"]}}
    assert carousel_mod._place_keyword(draft) == "seoul autumn foliage"
    assert carousel_mod._place_keyword({"topic": {"keywords": ["rejuran", "skin booster"]}}) == ""  # → 브랜드 색 표지


def test_render_carousel_without_keys_then_refresh_with_own_photo(env, monkeypatch):
    from PIL import Image
    monkeypatch.setattr(render_mod, "render_format", lambda: "carousel")
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    draft_id = make_draft(env)
    review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
    _approve(env, draft_id)
    assert render_mod.ready() and render_mod.main([]) == 0
    out = common.content_dir("rendered") / draft_id
    meta = common.load_json(out / "carousel.json")
    n = len(meta["slides"])
    assert meta["cover_photo"] == {"source": "none"} and meta["version"] == 1
    assert Image.open(out / meta["files"]["ig"][0]).size == (1080, 1350) and len(meta["files"]["ig"]) == n
    assert Image.open(out / meta["files"]["tt"][-1]).size == (1080, 1920)
    assert common.load_json(out / "history.json")[-1]["to"] == "rendered"
    assert "preview.jpg" in human_mod.list_message("rendered")                   # 텔레그램 미리보기 첨부
    # 직접 찍은 사진: 폴더 이름의 단어가 글에 있으면 표지로 → 상태 이동 없이 다시 만든다
    word = sorted(carousel_mod._words(common.load_draft(out)))[0]
    folder = carousel_mod.library_dir() / word
    folder.mkdir(parents=True)
    Image.new("RGB", (600, 900), (200, 120, 60)).save(folder / "mine.jpg")
    assert render_mod.main(["--refresh", draft_id]) == 0
    meta = common.load_json(out / "carousel.json")
    assert meta["version"] == 2 and meta["cover_photo"]["source"] == "library" and meta["cover_photo"]["file"] == "mine.jpg"
    assert (common.content_dir("rendered") / draft_id).exists()


def test_carousel_kit_lists_images_and_skips_youtube(env):
    path = _ready("2026-W40-02-carousel")
    common.save_json(path / "carousel.json", {"files": {"ig": ["carousel/ig_01.png"], "tt": ["carousel/tt_01.png"]}})
    kit = publish_mod.kit(path)
    assert set(kit["channels"]) == {"instagram", "tiktok"} and "youtube" in kit["skipped"]
    assert kit["channels"]["tiktok"]["images"] == ["carousel/tt_01.png"] and kit["format"] == "carousel"
    assert kit["channels"]["instagram"]["images"] == ["carousel/ig_01.png"] and "video" not in kit
    assert any("음악" in c for c in kit["channels"]["tiktok"]["checklist"])


# ---- 06 게시 키트 ----

publish_mod = importlib.import_module("pipeline.06_publish")


def _ready(draft_id, sponsor=None):
    draft = {"id": draft_id, "content_type": "sponsored" if sponsor else "procedure",
             "blog": {"title": "What is Rejuran?", "slug": "what-is-rejuran", "markdown": "x"},
             "shortform": {"title": "What is Rejuran? 45s", "hook": "Salmon DNA on your face?", "hashtags": ["#rejuran", "kbeauty"],
                           "lines": [], "on_screen_disclosure": "AI-generated content"}}
    if sponsor:
        draft["sponsor"] = sponsor
    path = common.content_dir("ready_to_publish") / draft_id
    common.save_json(path / "draft.json", draft)
    return path


def test_publish_kits_and_done_flow(env):
    _ready("2026-W40-01-what-is-rejuran")
    msg = publish_mod.main(["kits"])
    kit = common.load_json(common.content_dir("ready_to_publish") / "2026-W40-01-what-is-rejuran" / "kit.json")
    assert set(kit["channels"]) == {"tiktok", "instagram", "youtube"} and kit["skipped"] == {}
    assert "link in bio" in kit["channels"]["tiktok"]["caption"] and "#kbeauty" in kit["channels"]["tiktok"]["caption"]
    assert "https://skinboundkorea.com/what-is-rejuran/" in kit["channels"]["youtube"]["caption"]
    assert "#ad" not in kit["channels"]["tiktok"]["caption"] and len(kit["channels"]["youtube"]["title"]) <= 100
    assert any("AI" in c for c in kit["channels"]["tiktok"]["checklist"])
    with pytest.raises(ValueError, match="게시물 주소"):
        publish_mod.done("2026-W40-01-what-is-rejuran", "tiktok", "https://evil.example/tiktok.com")
    assert "남은 채널" in publish_mod.done("2026-W40-01-what-is-rejuran", "tiktok", "https://www.tiktok.com/@skinboundkorea/video/1")
    publish_mod.done("2026-W40-01-what-is-rejuran", "instagram", "https://www.instagram.com/reel/abc/")
    assert "published" in publish_mod.done("2026-W40-01-what-is-rejuran", "youtube", "https://youtube.com/shorts/xyz")
    assert (common.content_dir("published") / "2026-W40-01-what-is-rejuran" / "publish_log.json").exists()


def test_sponsored_kit_skips_tiktok_and_lists_platform_settings(env, tmp_path):
    _ready("sp-glow-1", sponsors_mod.validate(SPONSOR))
    kit = publish_mod.kit(common.content_dir("ready_to_publish") / "sp-glow-1")
    assert "tiktok" in kit["skipped"] and set(kit["channels"]) == {"instagram", "youtube"}
    assert kit["channels"]["instagram"]["caption"].startswith("#ad Sponsored by Glow Skin Clinic")
    assert any("브랜디드" in c for c in kit["channels"]["instagram"]["checklist"])
    with pytest.raises(ValueError, match="게시 채널이 아닙니다"):
        publish_mod.done("sp-glow-1", "tiktok", "https://www.tiktok.com/@x/video/1")


def test_publish_only_touches_ready_to_publish(env):
    path = common.content_dir("approved") / "x"
    common.save_json(path / "draft.json", {"id": "x"})
    with pytest.raises(ValueError, match="ready_to_publish"):
        publish_mod.kit(path)
    assert publish_mod.kits_message() == "" and publish_mod.status_message() == "게시 대기 없음"


# ---- 07 주간 리포트 ----

report_mod = importlib.import_module("pipeline.07_report")


def test_weekly_report_counts_pipeline_activity(env, monkeypatch, tmp_path):
    approved = make_draft(env)
    review_mod.review(common.content_dir("drafts") / approved, fetch=ok_fetch)
    _approve(env, approved)
    _ready("2026-W40-09-posted")
    publish_mod.kit(common.content_dir("ready_to_publish") / "2026-W40-09-posted")
    publish_mod.done("2026-W40-09-posted", "tiktok", "https://www.tiktok.com/@s/video/1")
    data = report_mod.collect(7)
    assert data["created"] >= 1 and data["moves"]["approved"] == 1 and data["posts"]["tiktok"] == 1
    assert data["waiting"]["ready_to_publish"] == 1
    monkeypatch.setattr(report_mod, "ROOT", tmp_path)
    monkeypatch.setattr(report_mod, "extras", lambda *a: ["🌐 블로그 글 1개 (스폰서 0)"])
    monkeypatch.setattr(report_mod, "headline", lambda *a: {"link_clicks": (77, 60)})
    monkeypatch.setattr(importlib.import_module("pipeline.trend"), "collect", lambda *a, **k: None)
    monkeypatch.setattr(report_mod, "link_stats", lambda: None)
    assert report_mod.main([]) == 0
    text = next((tmp_path / "reports" / "weekly").glob("*.md")).read_text(encoding="utf-8")
    summary, detail = text.split(report_mod.DETAIL_MARK)
    assert "전주 → 이번 주]" in summary and "링크 클릭 77 → 60 (−17)" in summary and "할 일: 게시 키트 1" in summary
    assert "승인 1" not in summary                                                 # 파이프라인 현황은 상세로
    assert "[주간 리포트 상세" in detail and "승인 1" in detail and "tiktok 1" in detail and "블로그 글 1개" in detail
    assert report_mod.detail_text() == detail.strip()                              # 텔레그램 "리포트 상세"
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("리포트 상세") == {"args": ["pipeline.07_report", "--detail"]}


def test_weekly_summary_shows_change_from_the_week_before(env, monkeypatch):
    trend = importlib.import_module("pipeline.trend")

    def row(slug, published, prev, now):
        return {"slug": slug, "title": slug.upper(), "date": date.fromisoformat(published), "views": [prev, now], "first7": None, "age": 30}
    windows = [{"from": date(2026, 11, 1), "to": date(2026, 11, 7), "new": 0, "existing": 60, "home": 20, "new_posts": 0},
               {"from": date(2026, 11, 8), "to": date(2026, 11, 14), "new": 4, "existing": 70, "home": 25, "new_posts": 1}]
    rows = [row("a", "2026-10-01", 10, 22), row("b", "2026-10-02", 12, 9), row("c", "2026-10-03", 8, 8),
            row("d", "2026-10-04", 15, 16), row("e", "2026-10-05", 15, 15), row("new", "2026-11-09", 0, 4)]
    data = {"windows": windows, "rows": rows, "rum": 41, "rum_prev": 27, "daily": []}
    assert trend.bot_suspect(data) == ""
    up, down = trend.movers(data)
    assert [r["slug"] for r in up] == ["a", "d"] and [r["slug"] for r in down] == ["b"]   # 새 글은 증감에서 뺀다

    social, ai = importlib.import_module("pipeline.social"), importlib.import_module("pipeline.ai_traffic")
    monkeypatch.setattr(importlib.import_module("pipeline.search_console"), "gsc_configured", lambda: False)
    monkeypatch.setattr(tracker_mod, "configured", lambda: False)
    views = {"n": 310}
    monkeypatch.setattr(social, "threads_reactions", lambda days: {"views": views["n"]})
    monkeypatch.setattr(ai, "crawls", lambda a, b: {"live": Counter({"ChatGPT": 22 if a == date(2026, 11, 8) else 17})})
    monkeypatch.setattr(ai, "referrals", lambda a, b: {"total": 0})
    links = ({"totals": {"clicks": 60}}, {"totals": {"clicks": 77}})
    today = date(2026, 11, 15)
    numbers = report_mod.with_history(report_mod.headline(data, links, today), today)
    waiting = {"waiting": {"drafts": 1, "rendered": 0, "ready_to_publish": 0}}
    text = report_mod.summary(waiting, numbers, data, ["🧭 신뢰 단계 점검"], today)
    assert text.startswith("[주간 리포트 2026-W46 · 11/08~11/14 · 전주 → 이번 주]")
    assert "글 조회 27 → 41 (+14)" in text and "서버 요청 60 → 74 (+14) · 홈 20 → 25 (+5)" in text
    assert "새 글 1편 · 서버 요청 4" in text and "링크 클릭 77 → 60 (−17)" in text
    assert "Threads 조회 – → 310" in text                                          # 전주를 직접 못 읽는 숫자: 첫 주
    assert "AI 실시간 조회 17 → 22 (+5) · AI 답변에서 온 방문 0 → 0 (±0)" in text
    assert "📈 10 → 22  A" in text and "📉 12 → 9  B" in text and "할 일: 검수 1" in text and "🧭 신뢰 단계 점검" in text
    assert "구글" not in text and "제휴" not in text                                # 못 읽은 항목은 줄을 내지 않는다
    views["n"] = 250                                                               # 다음 주: 쌓아 둔 값과 비교
    later = date(2026, 11, 22)
    assert report_mod.change(report_mod.with_history(report_mod.headline(data, links, later), later)["threads_views"]) == "310 → 250 (−60)"
    assert report_mod.change((0, 1), plus=True) == "+0 → +1"
    assert "threads_views" not in report_mod.headline(data, links, date(2026, 12, 6))  # text_social.until 뒤엔 Threads 줄 없음

    bots = {**data, "rows": [row(x, "2026-10-01", 30, 5) for x in "abcdef"]}      # 글이 전부 같이 움직인 주
    assert "절반 이하" in trend.bot_suspect(bots)
    text = report_mod.summary(waiting, numbers, bots, [], today)
    assert "수집 봇" in text and "📉" not in text
    assert "2배 이상 늘었음" in trend.bot_suspect({**data, "rows": [row(x, "2026-10-01", 5, 30) for x in "abcdef"]})


def test_site_share_images_and_icons(sponsored, tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    monkeypatch.setenv("SKIN_SITE_DIR", str(tmp_path / "dist"))
    monkeypatch.setattr(site_mod, "config", lambda: {**common.load_yaml("site.yaml"), "domain": "skinbound.example"})
    draft_id = make_sponsored(sponsored)
    review_mod.review(common.content_dir("drafts") / draft_id, fetch=ok_fetch)
    human_mod.list_message("drafts")
    human_mod.apply("1 병원확인\n1 승인", confirm=True)
    site_mod.build()
    dist = tmp_path / "dist"
    assert (dist / "og" / "rejuran.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" and (dist / "og" / "default.png").exists()
    assert (dist / "favicon.ico").read_bytes()[:4] == b"\x00\x00\x01\x00" and (dist / "apple-touch-icon.png").exists()
    assert (dist / "icon-512.png").exists() and '"/icon-192.png"' in (dist / "site.webmanifest").read_text(encoding="utf-8")
    post = (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert '<meta property="og:image" content="https://skinbound.example/og/rejuran.png">' in post
    assert 'twitter:card" content="summary_large_image"' in post and 'rel="icon" href="/favicon.ico"' in post
    first = (dist / "og" / "rejuran.png").read_bytes()
    site_mod.build()
    assert (dist / "og" / "rejuran.png").read_bytes() == first          # 같은 입력 → 같은 이미지 (변경 없으면 배포 안 함)


def test_pdf_text_extraction_handles_broken_files():
    assert web.pdf_to_text(b"%PDF-1.4 not really a pdf") == ""  # 손상·스캔 PDF → 빈 본문 (사람 확인)


# ---- X·Threads 소개 글 ----

social_mod = importlib.import_module("pipeline.social")
SOCIAL_LINK = {"x": "Salmon DNA on your face? Rejuran is a polynucleotide skin booster. Results vary; ask a licensed doctor.",
               "threads": "Rejuran is a polynucleotide skin booster popular in Korea. Downtime and results vary from person "
                          "to person, so ask a licensed doctor.\n→ what it is\n→ downtime",
               "fact_ids": ["F1"]}
SOCIAL = {"link": SOCIAL_LINK,
          "fact": {"x": "Rejuran tip: downtime is commonly 1-3 days. Confirm with a licensed doctor.",
                   "threads": "Rejuran tip: downtime is commonly 1-3 days, so plan sightseeing after. Confirm with a licensed doctor.",
                   "fact_ids": ["F1"]},
          "angle": {"x": "A common belief: boosters mean zero downtime. What sources say: 1-3 days is common.",
                    "threads": "A common belief: skin boosters mean zero downtime. What sources say: 1-3 days is common.",
                    "fact_ids": ["F1"]},
          "ask": {"x": "Planning a booster on a Korea trip: what's harder to fit in, downtime or sightseeing?",
                  "threads": "Planning a skin booster on a Korea trip: what's harder to fit in, the downtime or the sightseeing?",
                  "fact_ids": []}}
MONDAY = datetime(2026, 10, 12, 9, 30, tzinfo=social_mod.KST)


@pytest.fixture
def old_social(monkeypatch):
    """2026-11-10 이전 방식(X 수동 게시·AI-assisted 끝줄·Threads 승인 후 게시) — 설정을 되돌리면 그대로 돌아가야 한다."""
    real = social_mod.settings

    def settings():
        cfg = real()
        return {**cfg, "ai_label": True, "x": {**cfg["x"], "enabled": True}, "threads": {**cfg["threads"], "auto_post": False}}
    monkeypatch.setattr(social_mod, "settings", settings)


def _published(draft_id="2026-W40-01-what-is-rejuran", sponsor=None, state="approved", live=True):
    slug = "what-is-rejuran" if draft_id == "2026-W40-01-what-is-rejuran" else draft_id
    draft = {"id": draft_id, "content_type": "procedure", "facts": [{"id": "F1", "text": "Downtime is 1-3 days.", "url": URL}],
             "created_at": "2026-10-12T00:30:00+00:00", "blog": {"title": "What is Rejuran?", "slug": slug, "markdown": "x"},
             "shortform": {"hook": "Salmon DNA on your face?", "lines": []}}
    if sponsor:
        draft["sponsor"] = sponsor
    path = common.content_dir(state) / draft_id
    common.save_json(path / "draft.json", draft)
    if live:  # 블로그 배포 기록 (pipeline.site deploy 가 남기는 것)
        f = site_mod.state_file()
        slugs = common.load_json(f)["slugs"] if f.exists() else []
        common.save_json(f, {"hash": "h", "slugs": [*slugs, p["slug"]] if (p := next(
            (x for x in site_mod.collect_posts() if x["draft"]["id"] == draft_id), None)) else slugs})
    return path


def test_social_only_for_deployed_posts_and_x_length_counts_link(env, old_social):
    env.responses["social"] = SOCIAL
    _published(live=False)
    assert social_mod.pending_paths() == []                                     # 배포 전: 링크가 열리지 않으니 안 만든다
    _published("2026-W40-02-other", live=True)
    assert [p.name for p in social_mod.pending_paths()] == ["2026-W40-02-other"]
    draft = {"id": "d", "facts": [{"id": "F1", "text": "x"}], "blog": {"title": "t", "slug": "t"}}
    room = 280 - len(social_mod.X_LINK_FOOTER)                                  # X 새 글 소개는 링크를 답글로
    assert social_mod.check(draft, {"x": "a" * room, "threads": "ok"}) == []     # 끝줄까지 딱 280자
    assert any("너무 김 (281/280" in p for p in social_mod.check(draft, {"x": "a" * (room + 1), "threads": "ok"}))
    assert social_mod.x_length("Source: aad.org · x") == len("Source:  · x") + 23  # 도메인만 써도 X 는 링크로 센다


def test_social_compose_three_kinds_list_and_x_reply_link(env, old_social):
    env.responses["social"] = SOCIAL
    _published()
    assert social_mod.main(["compose"]) == 0
    data = common.load_json(common.content_dir("approved") / "2026-W40-01-what-is-rejuran" / "social.json")
    assert set(data["items"]) == {"link", "fact", "angle", "ask"} and all(i["status"] == "ready" for i in data["items"].values())
    link = data["items"]["link"]["channels"]
    assert link["x"]["text"].endswith(social_mod.X_LINK_FOOTER) and "http" not in link["x"]["text"]   # X 본문엔 링크 없음
    assert link["x"]["reply"] == "Full guide with sources: https://skinboundkorea.com/what-is-rejuran/"
    assert link["threads"]["text"].endswith("AI-assisted guide with sources: https://skinboundkorea.com/what-is-rejuran/")
    fact = data["items"]["fact"]["channels"]
    assert fact["threads"]["text"].endswith("Source: pubmed.ncbi.nlm.nih.gov · AI-assisted, not medical advice")
    assert all(social_mod.x_length(i["channels"]["x"]["text"]) <= 280 for i in data["items"].values())
    msg = social_mod.list_message()
    assert "1. [새 글 소개]" in msg and "3. [여행 팁·흔한 오해]" in msg and "https://x.com/intent/post?text=Salmon%20DNA" in msg
    with pytest.raises(social_mod.SocialError, match="게시물 주소"):
        social_mod.record(social_mod.resolve("1"), "x", "https://evil.example/x.com")
    out = social_mod.record(social_mod.resolve("1"), "x", "https://x.com/Skinboundkorea/status/123?s=20")
    assert "`Full guide with sources: https://skinboundkorea.com/what-is-rejuran/`" in out and "intent" not in out
    assert "x ✅ https://x.com/Skinboundkorea/status/123\n" in social_mod.list_message() + "\n"   # 공유 꼬리표 제거
    fact_out = social_mod.record(social_mod.resolve("2"), "x", "https://x.com/Skinboundkorea/status/124")
    assert "↩️" not in fact_out                                                  # 링크 없는 글은 답글 없음
    assert social_mod.pending_paths() == []                                     # 한 번만 만든다


@pytest.mark.parametrize("text,problem", [
    ("Visit Glow Skin Clinic for Rejuran.", "병원명"),
    ("Rejuran costs 300 dollars.", "사실 목록에 없는 수치"),
    ("Downtime is 1-3 days. See https://example.com", "링크"),
    ("The best skin booster in Korea.", "금지 표현"),
    ("Rejuran explained. " * 30, "너무 김"),
])
def test_social_check_blocks_rule_violations(text, problem):
    draft = {"id": "d", "facts": [{"id": "F1", "text": "Downtime is 1-3 days."}], "blog": {"title": "t", "slug": "t"}}
    problems = social_mod.check(draft, {"x": text, "threads": "Downtime is 1-3 days. Ask a licensed doctor."})
    assert any(problem in p for p in problems), problems
    assert social_mod.check(draft, {"x": "Downtime is 1-3 days; ask a licensed doctor.", "threads": "ok"}) == []


def test_social_blocked_kind_retried_alone_and_sponsored_skipped(env):
    env.responses["social"] = {**SOCIAL, "link": {**SOCIAL_LINK, "x": "The best clinic trick."},
                               "fact": {**SOCIAL["fact"], "fact_ids": []}}
    path = _published()
    data = social_mod.compose(path)
    assert data["items"]["link"]["status"] == "blocked" and len([c for c in env.calls if c[0] == "social"]) == 2
    assert any("근거 사실" in p for p in data["items"]["fact"]["problems"])            # 사실 글은 출처 사실이 있어야
    assert data["items"]["angle"]["status"] == "ready"
    assert "⛔" in social_mod.list_message()
    with pytest.raises(social_mod.SocialError, match="검사"):
        social_mod.post(path, "threads")
    _published("sp-glow-1", sponsor=sponsors_mod.validate(SPONSOR))
    assert [p.name for p in social_mod.pending_paths()] == []                    # 스폰서 글: 정책 확인 전 제외


def test_social_daily_queue_link_first_then_facts_and_sunday_roundup(env, monkeypatch, old_social):
    env.responses["social"] = SOCIAL
    social_mod.compose(_published())
    assert social_mod.daily_message(MONDAY.replace(hour=8)) == ""                # 9시 전
    msg = social_mod.daily_message(MONDAY)
    assert msg.startswith("[오늘의 SNS 글 1/2] 10/12(월) · 새 글 소개 — What is Rejuran?")
    assert "'오늘 게시 완료 x <주소>' → 답글로 붙일 블로그 링크 문구" in msg
    assert social_mod.daily_message(MONDAY.replace(hour=15)) == ""               # 칸마다 한 번 (9시 칸은 보냄)
    evening = social_mod.daily_message(MONDAY.replace(hour=20))                  # 20시 두 번째 칸 (2026-10-29)
    assert evening.startswith("[오늘의 SNS 글 2/2] 10/12(월) · 사실 하나")
    assert social_mod.daily_message(MONDAY.replace(hour=22)) == ""
    monkeypatch.setattr(social_mod, "now_kst", lambda: MONDAY.replace(hour=21))
    assert social_mod.resolve("오늘").kind == "fact"                              # "오늘" = 가장 최근에 보낸 칸
    assert "여행 팁·흔한 오해" in social_mod.daily_message(MONDAY + timedelta(days=1))
    assert "독자에게 질문" in social_mod.daily_message(MONDAY + timedelta(days=2))
    assert social_mod.daily_message(MONDAY + timedelta(days=3)) == ""            # 보낼 게 없으면 조용히
    assert social_mod.daily_message(MONDAY + timedelta(days=4)) == ""
    _published("2026-W41-08-laser")                                             # 정리 글은 그 주 2편 이상일 때만
    sunday = social_mod.daily_message(MONDAY + timedelta(days=6))
    assert "한 주 정리" in sunday and "%E2%86%92%20What%20is%20Rejuran%3F" in sunday   # 작성 링크 안: "→ What is Rejuran?"
    monkeypatch.setattr(social_mod, "now_kst", lambda: MONDAY + timedelta(days=7, hours=1))  # 자정 넘겨 답해도
    assert social_mod.resolve("오늘") == social_mod.Ref("roundup-2026-W42", "roundup")
    out = social_mod.record("오늘", "x", "https://x.com/Skinboundkorea/status/9")
    assert "`All guides with sources: https://skinboundkorea.com/`" in out
    social_mod.compose(_published("2026-W41-08-laser"))
    sunday_eve = (MONDAY + timedelta(days=6)).replace(hour=20)
    monkeypatch.setattr(social_mod, "BACKLOG", 99)
    assert social_mod.daily_message(sunday_eve) == ""                            # 일요일은 정리 1개만 (밀린 글 없으면)
    monkeypatch.setattr(social_mod, "BACKLOG", 1)
    assert "[오늘의 SNS 글 2/2]" in social_mod.daily_message(sunday_eve)          # 밀려 있으면 일요일도 2개


def test_social_daily_waits_for_todays_blog_post(env, monkeypatch):
    env.responses["social"] = SOCIAL
    social_mod.compose(_published())
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: {"days": [0, 2, 4], "hour": 7})
    common.save_json(site_mod.schedule_file(), {"2026-W40-01-what-is-rejuran": {"date": "2026-10-01", "at": ""},
                                                "2026-W40-09-later": {"date": "2026-10-12", "at": ""}})
    _published("2026-W40-09-later", live=False)
    assert social_mod.daily_message(MONDAY) == ""                               # 오늘 글이 아직 안 올라옴 → 정오까지 대기
    assert "새 글 소개" in social_mod.daily_message(MONDAY.replace(hour=12))     # 정오 지나면 남은 글이라도


def test_social_old_format_keeps_posted_link_and_adds_new_kinds(env):
    env.responses["social"] = SOCIAL
    path = _published()
    common.save_json(path / "social.json", {
        "draft_id": path.name, "title": "What is Rejuran?", "created_at": "2026-10-08T15:50:14+00:00",
        "blog_url": "https://skinboundkorea.com/what-is-rejuran/", "status": "ready", "problems": [],
        "posts": {"x": {"text": "old x", "posted": {"url": "https://x.com/a/status/1", "at": "t"}},
                  "threads": {"text": "old t", "posted": {"url": "https://www.threads.com/share/B", "at": "t"}}}})
    assert [p.name for p in social_mod.pending_paths()] == [path.name]           # fact·angle 이 없다
    data = social_mod.compose(path)
    assert data["items"]["link"]["channels"]["x"]["posted"]["url"] == "https://x.com/a/status/1"
    assert {"fact", "angle"} <= set(data["items"]) and social_mod.pending_paths() == []
    assert "사실 하나" in social_mod.daily_message(MONDAY)                         # 이미 올린 소개는 다시 안 보낸다


def test_blog_publish_schedule_assigns_mon_wed_fri_one_per_day(env, monkeypatch):
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: {"days": [0, 2, 4], "hour": 7})
    saturday = datetime(2026, 10, 10, 11, 0, tzinfo=site_mod.KST)
    monkeypatch.setattr(site_mod, "now_kst", lambda: saturday)
    _published("2026-W41-07-a", live=False)
    _published("2026-W41-09-b", live=False)
    assert site_mod.collect_posts() == []                                       # 아직 게시일 전
    sched = common.load_json(site_mod.schedule_file())
    assert [sched[k]["date"] for k in ("2026-W41-07-a", "2026-W41-09-b")] == ["2026-10-12", "2026-10-14"]
    assert "10/12(월) 07:00" in site_mod.schedule_message()
    monkeypatch.setattr(site_mod, "now_kst", lambda: datetime(2026, 10, 12, 7, 5, tzinfo=site_mod.KST))
    posts = site_mod.collect_posts()
    assert [p["draft"]["id"] for p in posts] == ["2026-W41-07-a"] and posts[0]["date"].startswith("2026-10-12T07:00")


def test_threads_api_post_and_token_refresh(env, tmp_path, monkeypatch, old_social):
    env.responses["social"] = SOCIAL
    path = _published()
    social_mod.compose(path)
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "old")
    monkeypatch.setenv("THREADS_TOKEN_FILE", str(tmp_path / "tok" / "threads.json"))
    calls = []

    def fake_http(method, url, params=None, headers=None, body=None):
        calls.append((method, url, dict(params or {})))
        if "refresh_access_token" in url:
            return {"access_token": "new", "expires_in": 5184000}
        if url.endswith("/me"):
            return {"id": "42", "username": "skinboundkorea"}
        if url.endswith("/42/threads"):
            return {"id": "c1"}
        if url.endswith("/threads_publish"):
            return {"id": "p1"}
        return {"permalink": "https://www.threads.net/@skinboundkorea/post/abc"}
    monkeypatch.setattr(social_mod, "_http", fake_http)
    out = social_mod.post(path, "threads")
    assert "threads 게시 기록" in out
    create = next(c for c in calls if c[1].endswith("/42/threads"))
    assert create[2]["media_type"] == "TEXT" and create[2]["access_token"] == "new" and "AI-assisted" in create[2]["text"]
    saved = tmp_path / "tok" / "threads.json"
    assert json.loads(saved.read_text())["access_token"] == "new"
    if sys.platform != "win32":  # Windows 는 유닉스 권한(600)을 지원하지 않는다 — 토큰 파일은 사용자 홈 폴더 아래라 그대로 둔다
        assert oct(saved.stat().st_mode)[-3:] == "600"
    calls.clear()
    social_mod.threads_token()
    assert not any("refresh" in c[1] for c in calls)                          # 50일 안이면 다시 갱신하지 않음
    assert "이미 게시됨" in social_mod.post(path, "threads")


def test_threads_auth_exchanges_code_for_long_token(env, tmp_path, monkeypatch):
    with pytest.raises(social_mod.SocialError, match="THREADS_APP_ID"):
        social_mod.threads_auth_url()
    monkeypatch.setenv("THREADS_APP_ID", "990")
    monkeypatch.setenv("THREADS_APP_SECRET", "sec")
    monkeypatch.setenv("THREADS_TOKEN_FILE", str(tmp_path / "tok.json"))
    url = social_mod.threads_auth_url("s1")
    assert url.startswith("https://threads.com/oauth/authorize?client_id=990&redirect_uri=https%3A%2F%2Flocalhost%2F")
    assert "scope=threads_basic%2Cthreads_content_publish" in url and "response_type=code" in url
    assert social_mod.code_from("https://localhost/?code=AQBx-h&state=s1#_") == "AQBx-h"
    with pytest.raises(social_mod.SocialError, match="취소"):
        social_mod.code_from("https://localhost/?error=access_denied&error_description=The+user+denied")
    calls = []

    def fake_http(method, url, params=None, headers=None, body=None):
        calls.append((method, url, params, body))
        if url.endswith("/oauth/access_token"):
            return {"access_token": "short", "user_id": 1}
        if url.endswith("/access_token"):
            return {"access_token": "long", "expires_in": 5184000}
        return {"id": "42", "username": "skinboundkorea"}
    monkeypatch.setattr(social_mod, "_http", fake_http)
    assert social_mod.threads_connect("https://localhost/?code=AQBx-h#_") == "skinboundkorea"
    form = dict(urllib.parse.parse_qsl(calls[0][3].decode()))
    assert calls[0][0] == "POST" and calls[0][1] == "https://graph.threads.com/oauth/access_token"
    assert form == {"client_id": "990", "client_secret": "sec", "grant_type": "authorization_code",
                    "redirect_uri": "https://localhost/", "code": "AQBx-h"}
    assert calls[1][2] == {"grant_type": "th_exchange_token", "client_secret": "sec", "access_token": "short"}
    saved = json.loads((tmp_path / "tok.json").read_text())
    assert saved["access_token"] == "long" and saved["refreshed_at"]
    assert social_mod.threads_token() == "long" and len(calls) == 3                  # 방금 받은 토큰은 바로 갱신하지 않음


def test_load_env_file_fills_only_missing_values(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("# c\nA_KEY=one\nB_KEY=\nC_KEY=three\n", encoding="utf-8")
    monkeypatch.delenv("A_KEY", raising=False)
    monkeypatch.delenv("B_KEY", raising=False)
    monkeypatch.setenv("C_KEY", "kept")
    common.load_env_file(f)
    assert os.environ["A_KEY"] == "one" and "B_KEY" not in os.environ and os.environ["C_KEY"] == "kept"
    monkeypatch.delenv("A_KEY")


def test_x_api_is_optional_and_signed(env, monkeypatch):
    with pytest.raises(social_mod.SocialError, match="유료"):
        social_mod.x_post("hi")
    for k in social_mod.X_KEYS:
        monkeypatch.setenv(k, "k-" + k.lower())
    header = social_mod._oauth1_header("POST", social_mod.X_API)
    assert header.startswith("OAuth ") and 'oauth_signature_method="HMAC-SHA1"' in header and "oauth_signature=" in header
    sent = {}
    monkeypatch.setattr(social_mod, "_http", lambda m, u, params=None, headers=None, body=None:
                        sent.update(body=json.loads(body), auth=headers["authorization"]) or {"data": {"id": "99"}})
    assert social_mod.x_post("hello") == "https://x.com/i/web/status/99" and sent["body"] == {"text": "hello"}


def test_blog_publish_reminder_evening_before_and_morning_of_empty_day(env, monkeypatch):
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: {"days": [0, 2, 4], "hour": 7})
    sunday = datetime(2026, 10, 11, 18, 5, tzinfo=site_mod.KST)
    assert site_mod.publish_reminder(sunday.replace(hour=17)).startswith("📅 다음 주")   # 18시 전: 주말 점검만
    msg = site_mod.publish_reminder(sunday)
    assert msg.startswith("⏰ 내일(10/12 월) 블로그에 올라갈 글이 없습니다") and "주제 후보" in msg
    assert site_mod.publish_reminder(sunday.replace(hour=22)) == ""             # 한 번만
    _published("2026-W41-07-a", state="drafts", live=False)
    monday = datetime(2026, 10, 12, 9, 10, tzinfo=site_mod.KST)
    assert "오늘(10/12 월)" in (m := site_mod.publish_reminder(monday)) and "검수 대기 초안 1건 — 승인하면 바로" in m
    monkeypatch.setattr(site_mod, "now_kst", lambda: datetime(2026, 10, 13, 18, 30, tzinfo=site_mod.KST))
    _published("2026-W41-09-b", live=False)                                      # 승인된 글 → 수요일 배정
    assert site_mod.publish_reminder(datetime(2026, 10, 13, 18, 30, tzinfo=site_mod.KST)) == ""


def test_site_tracks_modified_date_and_pings_indexnow_for_new_and_changed(site_env, monkeypatch):
    monkeypatch.setattr(site_mod, "config", lambda: {**site_mod.load_yaml("site.yaml"), "domain": "skinbound.example",
                                                     "indexnow_key": "k123", "cloudflare_project": "p"})
    path = _published("2026-W40-01-what-is-rejuran", live=False)
    draft = common.load_json(path / "draft.json")
    common.save_json(path / "draft.json", {**draft, "created_at": "2026-09-01T00:00:00+00:00"})
    pinged = []
    monkeypatch.setattr(site_mod, "indexnow", lambda cfg, urls: pinged.append(urls) or "🔎 IndexNow")
    monkeypatch.setattr(site_mod.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0})())
    msg = site_mod.deploy()
    assert "IndexNow" in msg and pinged[-1] == ["https://skinbound.example/what-is-rejuran/", "https://skinbound.example/"]
    assert (site_mod.dist_dir() / "k123.txt").read_text() == "k123"                 # 소유 확인 파일
    html_ = (site_mod.dist_dir() / "what-is-rejuran" / "index.html").read_text(encoding="utf-8")
    assert "Published 2026-09-01" in html_ and "Updated" not in html_.split("min read")[0].split("Published")[1]
    assert '"sameAs": ["https://www.threads.com/@skinboundkorea"' in html_
    draft = common.load_json(path / "draft.json")
    draft["blog"]["markdown"] = "y"                                                  # 게시 뒤 내용 수정
    common.save_json(path / "draft.json", draft)
    msg = site_mod.deploy()
    assert "- 수정: https://skinbound.example/what-is-rejuran/" in msg and pinged[-1][0].endswith("/what-is-rejuran/")
    html_ = (site_mod.dist_dir() / "what-is-rejuran" / "index.html").read_text(encoding="utf-8")
    assert "<span>Updated 20" in html_ and '"dateModified": "20' in html_
    assert html_.index('<p class="revised">Last revised 20') > html_.index("<h2>Sources</h2>")   # 글 끝에 작게 (2026-12-23)
    assert "Short answer" not in html_                                   # 11/21 전 글의 도입부는 상자에 안 넣는다
    draft["blog"]["markdown"] = "A short reply.\n\n## Next\n\nMore."
    draft["revisions"] = [{"at": "2026-12-23T06:00:00+00:00", "note": "일괄 개정", "kind": "refresh"}]
    common.save_json(path / "draft.json", draft)
    site_mod.deploy()
    html_ = (site_mod.dist_dir() / "what-is-rejuran" / "index.html").read_text(encoding="utf-8")
    assert '<section class="short"><p class="label">Short answer</p><p>A short reply.</p>' in html_   # 개정 때 도입부를 고친 글
    about = (site_mod.dist_dir() / "about" / "index.html").read_text(encoding="utf-8")   # 수정 기록은 About 에도
    assert "Posts changed after they were first published" in about and '<a href="/what-is-rejuran/">' in about


def test_about_names_the_operator_and_never_claims_registration(site_env):
    cfg = {**site_mod.load_yaml("site.yaml"), "domain": "skinbound.example"}
    page = site_mod.render_about(cfg, [])
    assert "Who runs Skinbound" in page and "run by an independent publisher based in Seoul, South Korea." in page
    assert "publishing since October 2026" in page and 'rel="me">Threads</a>' in page
    assert "not a registered foreign-patient facilitator" in page and "registration no." not in page
    assert "planned for 2027" in page                                              # 계획이라고만 쓴다
    assert '"foundingDate": "2026-10"' in page and '"addressCountry": "KR"' in page and "legalName" not in page
    assert "No post has been changed after publication so far." in page and 'href="/policies/"' in page
    assert "0 sponsored or partner posts" in site_mod.render_policies(cfg, [])     # 수익 현황 숫자는 정책 페이지로 (2026-12-23)
    corp = {**cfg, "operator": {**cfg["operator"], "legal_name": "Skinbound Co., Ltd.", "representative": "Hong Gildong",
                                "business_no": "123-45-67890"}}                    # 법인 설립 뒤 칸만 채운다
    page = site_mod.render_about(corp, [])
    assert ("operated by <strong>Skinbound Co., Ltd.</strong> (business registration no. 123-45-67890; "
            "representative: Hong Gildong)") in page and '"legalName": "Skinbound Co., Ltd."' in page
    assert "not a registered foreign-patient facilitator" in page                  # 유치업 등록번호가 없으면 그대로
    done = {**corp, "operator": {**corp["operator"], "facilitator_no": "A-2027-01-01-0001"}}
    page = site_mod.render_about(done, [])
    assert "registered foreign-patient facilitator in Korea (registration no. A-2027-01-01-0001)" in page
    assert "we do not arrange" not in page
    assert "Who runs" not in site_mod.render_about({**cfg, "operator": {}}, [])   # 설정이 없으면 단락을 내지 않는다


def test_ai_traffic_classifies_referrers_and_bots():
    ai = importlib.import_module("pipeline.ai_traffic")
    assert ai.ai_service("chatgpt.com") == "ChatGPT" and ai.ai_service("www.perplexity.ai") == "Perplexity"
    assert ai.ai_service("m.facebook.com") is None
    assert ai.bot_name("Mozilla/5.0 ... compatible; ChatGPT-User/1.0; +https://openai.com/bot") == ("live", "ChatGPT")
    assert ai.bot_name("Mozilla/5.0 (compatible; PerplexityBot/1.0)") == ("index", "Perplexity 색인")
    assert ai.bot_name("Mozilla/5.0 Chrome/120") is None


def test_blog_weekend_check_lists_next_week_slots(env, monkeypatch):
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: {"days": [0, 2, 4], "hour": 7})
    saturday = datetime(2026, 10, 10, 10, 30, tzinfo=site_mod.KST)
    monkeypatch.setattr(site_mod, "now_kst", lambda: saturday)
    _published("2026-W41-07-a", live=False)                                      # → 월 배정
    common.save_json(common.content_dir("approved") / "2026-W41-07-a" / "review.json", {"grade": "caution", "findings": [
        {"check": "cross", "severity": "caution", "message": "[blog/major] Side effects not mentioned → add", "quote": ""}]})
    msg = site_mod.publish_reminder(saturday)
    assert msg.startswith("📅 다음 주 블로그 현황 (10/12~)")
    assert "월 ✅ [W41-07] What is Rejuran? ⚠️ — 지적 1건 남음 (Side effects not mentioned)" in msg
    assert "수 ❌ 비어 있음" in msg and "W41-07(⚠️ 승인됨" in msg and "빈 날 2개" in msg
    assert site_mod.publish_reminder(saturday.replace(hour=12)) == ""               # 하루 한 번
    assert site_mod.publish_reminder(saturday.replace(hour=9)) == ""
    _published("2026-W41-09-b", live=False)
    _published("2026-W41-10-c", live=False)                                         # 다음 주가 다 참
    sunday = saturday + timedelta(days=1)
    assert site_mod.publish_reminder(sunday) == ""                                  # 일요일: 남은 일 없으면 조용히
    _published("2026-W41-11-d", state="drafts", live=False)
    common.save_json(site_mod.reminder_file(), [])
    assert "🕓 검수 대기 [W41-11]" in site_mod.publish_reminder(sunday)               # 검수 대기가 있으면 다시
    assert not web.is_clinic_host("https://www.leedsth.nhs.uk/patients/resources/after-your-laser-treatment/")
    assert not web.is_clinic_host("https://dermatology.ucsf.edu/aftercare")       # 공공·대학 병원 환자 안내문은 출처 가능


def test_reopen_unpublished_post_keeps_its_slot_and_block_needs_confirm(env, monkeypatch):
    human = importlib.import_module("pipeline.03_review")
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: {"days": [0, 2, 4], "hour": 7})
    monkeypatch.setattr(site_mod, "now_kst", lambda: datetime(2026, 10, 10, 16, 0, tzinfo=site_mod.KST))
    _published("2026-W41-07-a", state="rendered", live=False)
    site_mod.collect_posts()                                                        # → 월 배정
    human.build_batch("rendered")
    out = human.apply("1 되돌리기: best 빼고 경복궁 공식 출처 보강", stage="rendered")
    assert "검수로 되돌림 + 수정 요청" in out[0] and (common.content_dir("drafts") / "2026-W41-07-a").exists()
    assert site_mod.publish_reminder(datetime(2026, 10, 11, 18, 5, tzinfo=site_mod.KST)).count("⏰ 내일(10/12 월)") == 1
    for f in importlib.import_module("pipeline.worker").requests_dir().glob("*.json"):
        f.unlink()                                                                      # 워커가 수정 요청을 처리한 뒤
    common.save_json(common.content_dir("drafts") / "2026-W41-07-a" / "review.json", {"grade": "block", "findings": []})
    human.build_batch("drafts")
    out = human.apply("1 승인")[0]                                                  # 번호로 고르면 ⛔ 도 승인 (2026-11-05)
    assert "승인 → approved" in out and "⛔ 걸린 항목 그대로" in out
    assert common.load_json(site_mod.schedule_file())["2026-W41-07-a"]["date"] == "2026-10-12"   # 같은 날 유지
    human.build_batch("approved")
    common.save_json(site_mod.state_file(), {"hash": "h", "slugs": ["2026-w41-07-a"]})
    assert "이미 블로그에 게시된" in human.apply("1 되돌리기", stage="approved")[0]


def test_ncbi_pages_use_eutilities():
    assert web.ncbi_api_url("https://pmc.ncbi.nlm.nih.gov/articles/PMC12471997/").endswith("db=pmc&id=PMC12471997&rettype=xml")
    assert "db=pubmed&id=26719647" in web.ncbi_api_url("https://pubmed.ncbi.nlm.nih.gov/26719647/")
    assert web.ncbi_api_url("https://www.aad.org/x") is None


def test_review_message_in_korean_with_stable_post_number(env):
    common.save_json(common.content_dir("topics") / "2026-W40.json", TOPICS)
    created = make_draft(env)
    path = common.find_draft(created if isinstance(created, str) else created["id"])[1]
    translate = importlib.import_module("pipeline.translate")
    texts = translate.source_texts(path)
    env.responses["translate"] = {"findings": [f"지적 {i}" for i, _ in enumerate(texts["findings"])],
                                  "medical": [f"의료 문장 {i} [F1]" for i, _ in enumerate(texts["medical"])],
                                  "practice": [], "script": [f"대본 {i}" for i, _ in enumerate(texts["script"])],
                                  "blog": "## 리쥬란(Rejuran)이란?\n한국어 본문 [F1]"}
    assert translate.ensure_stage("drafts") == 1 and translate.cached(path) is not None
    human_mod.build_batch("drafts")
    msg = human_mod.draft_message(path, 1, 1)
    assert msg.startswith("[초안 1/1 · 글번호 W40-01]") and "🇰🇷 검수용 한국어 번역" in msg and "대본 0" in msg
    doc = human_mod.review_doc(path).read_text(encoding="utf-8")
    assert "## 블로그 (한국어 번역)" in doc and "한국어 본문" in doc and "본문 [F1]" not in doc and "## 원문(영어) — 블로그" in doc
    draft = common.load_json(path / "draft.json")
    draft["blog"]["markdown"] += "\nNew sentence."                                       # 내용이 바뀌면 다시 번역
    common.save_json(path / "draft.json", draft)
    assert translate.cached(path) is None
    assert "승인 → approved" in human_mod.apply("w40 01 승인", confirm=True)[0]             # 글번호로 답해도 된다 (띄어 써도)
    human_mod.build_batch("drafts")                                                      # 새 번호표엔 없는 글번호 (자동 승인된 글)
    with pytest.raises(human_mod.ReplyError, match=r"W40-01 은 .*지금: approved.*되돌리기"):  # 이미 승인된 글번호 = 어디 있는지 알림
        human_mod.apply("W40-01 승인", confirm=True)


def test_shortform_off_hides_script_everywhere(env, monkeypatch):
    for name in ("pipeline.02b_auto_review", "pipeline.03_review", "pipeline.translate"):
        monkeypatch.setattr(importlib.import_module(name), "shortform_on", lambda: False)
    monkeypatch.setattr(common, "load_yaml", lambda n, _o=common.load_yaml: {"shortform": {"format": False}} if n == "channels.yaml" else _o(n))
    assert common.shortform_on() is False                                           # YAML 의 off(=False) 도 꺼짐
    created = make_draft(env)
    path = common.find_draft(created if isinstance(created, str) else created["id"])[1]
    human_mod.build_batch("drafts")
    msg = human_mod.draft_message(path, 1, 1)
    assert "🎬" not in msg and "(대본)" not in msg and "s)" not in msg.splitlines()[0]
    doc = human_mod.review_doc(path).read_text(encoding="utf-8")
    assert "## 숏폼 대본" not in doc
    assert importlib.import_module("pipeline.translate").source_texts(path)["script"] == []


def test_approve_waits_for_pending_revise(env):
    created = make_draft(env)
    draft_id = created if isinstance(created, str) else created["id"]
    human_mod.build_batch("drafts")
    assert "수정 요청 접수" in human_mod.apply("1 수정: best 빼기")[0]
    assert "🛠 수정 요청 처리 중" in human_mod.apply("1 승인", confirm=True)[0]     # 수정이 버려지지 않게
    assert (common.content_dir("drafts") / draft_id).exists()


@pytest.mark.parametrize("text,flagged", [
    ("This serum heals damaged skin overnight.", True),
    ("A cream that treats acne.", True),
    ("Treat PA and SPF numbers as a helpful guide.", False),
    ("Ask your treating clinic first.", False),
    ("Use gentle products while your skin is healing.", False),
    ('No cosmetic may claim it will "treat" a skin condition.', False),
])
def test_cosmetic_rule_skips_non_claim_uses(text, flagged):
    m = review_mod.COSMETIC_PATTERNS.search(text)
    assert m and (not review_mod._cosmetic_context_ok(text, m)) == flagged


def test_auto_approve_only_clean_unsampled_passes(env, monkeypatch):
    review = importlib.import_module("pipeline.03_review")
    report = importlib.import_module("pipeline.07_report")
    monkeypatch.setattr(common, "load_yaml", lambda n, _o=common.load_yaml:
                        {"review": {"trust_start": "2026-10-05", "trust_stage": 2}} if n == "channels.yaml" else _o(n))
    ids = [f"2026-W46-{i:02d}-post" for i in range(1, 40)]
    free = [i for i in ids if not review.human_sampled(i, 20)]
    sampled = next(i for i in ids if review.human_sampled(i, 20))

    def make(draft_id, grade="pass", human=(), **extra):
        path = common.content_dir("drafts") / draft_id
        path.mkdir(parents=True)
        common.save_json(path / "draft.json", {"id": draft_id, "topic": {"title": draft_id}, "blog": {"title": draft_id, "markdown": "x"}, "facts": [], **extra})
        common.save_json(path / "review.json", {"grade": grade, "always_human": list(human), "findings": []})
    good, caution, priced, sponsored, revised = free[:5]
    make(good); make(sampled); make(caution, "caution"); make(priced, human=["가격 포함"])
    make(sponsored, sponsor={"name_ko": "병원"}); make(revised, revisions=[{"note": "고쳐"}])

    message = review.auto_approve_message()
    assert (common.content_dir("approved") / good).exists() and "W46" in message
    for other in (sampled, caution, priced, sponsored, revised):
        assert (common.content_dir("drafts") / other).exists()
    assert not review.auto_approve_message()                                # 두 번 돌려도 그대로

    review.build_batch("approved")
    review.apply("1 되돌리기", "approved")                                   # 되돌린 글은 다시 자동 승인되지 않는다
    assert (common.content_dir("drafts") / good).exists() and not review.auto_candidates()
    rows = (common.log_dir() / "review_agreement.csv").read_text(encoding="utf-8")
    assert ",auto," in rows and ",auto_undone," in rows
    assert report.agreement(date(2000, 1, 1)) == (0, 1)                      # 자동 승인 줄은 일치율에 안 들어간다


def test_stage_four_auto_approves_every_clean_pass_but_nothing_else(env, monkeypatch):
    """2026-11-10: ✅ 는 표본 없이 전부 자동 승인. ⚠️·⛔·사람 확인 항목·스폰서·수정 요청 글은 그대로 사람."""
    review = importlib.import_module("pipeline.03_review")
    monkeypatch.setattr(common, "load_yaml", lambda n, _o=common.load_yaml:
                        {"review": {"trust_stage": 4}} if n == "channels.yaml" else _o(n))
    ids = [f"2026-W46-{i:02d}-post" for i in range(1, 40)]
    sampled = [i for i in ids if review.human_sampled(i, 20)][:2]            # 2단계였다면 사람에게 갔을 글
    rest = [i for i in ids if i not in sampled]

    def make(draft_id, grade="pass", human=(), **extra):
        path = common.content_dir("drafts") / draft_id
        path.mkdir(parents=True)
        common.save_json(path / "draft.json", {"id": draft_id, "topic": {"title": draft_id}, "blog": {"title": draft_id, "markdown": "x"}, "facts": [], **extra})
        common.save_json(path / "review.json", {"grade": grade, "always_human": list(human), "findings": []})
    caution, block, priced, sponsored, revised = rest[:5]
    for i in sampled:
        make(i)
    make(caution, "caution"); make(block, "block"); make(priced, human=["가격 포함"])
    make(sponsored, sponsor={"name_ko": "병원"}); make(revised, revisions=[{"note": "고쳐"}])
    assert sorted(p.name for p in review.auto_candidates()) == sorted(sampled)
    review.auto_approve_message()
    assert all((common.content_dir("approved") / i).exists() for i in sampled)
    for other in (caution, block, priced, sponsored, revised):
        assert (common.content_dir("drafts") / other).exists()
    assert int(_real_channels()["review"]["trust_stage"]) == 4               # 실제 설정도 4단계


def _real_channels() -> dict:
    import yaml
    return yaml.safe_load((common.ROOT / "config" / "channels.yaml").read_text(encoding="utf-8"))


def test_auto_approve_off_in_stage_one(env, monkeypatch):
    review = importlib.import_module("pipeline.03_review")
    monkeypatch.setattr(common, "load_yaml", lambda n, _o=common.load_yaml:
                        {"review": {"trust_stage": 1}} if n == "channels.yaml" else _o(n))
    assert review.auto_candidates() == [] and review.auto_approve_message() == ""


def test_trend_compares_finished_weeks_and_splits_new_posts(env):
    trend = importlib.import_module("pipeline.trend")
    posts = [{"slug": "old", "date": "2026-10-01T07:00:00+09:00", "draft": {"blog": {"title": "Old"}}},
             {"slug": "new", "date": "2026-10-28T07:00:00+09:00", "draft": {"blog": {"title": "New"}}}]
    calls = []

    def fetch(a, b):
        calls.append((a, b))
        if a < date(2026, 10, 18):
            raise RuntimeError("too old")
        if str(b) == "2026-11-01" or a == date(2026, 10, 28):
            return {"/new/": 9}
        return {"/old/": 5 if a == date(2026, 10, 18) else 8, "/new/": 3, "/": 40}
    data = trend.collect(date(2026, 11, 2), posts=posts, fetch=fetch, rum=lambda a, b: {"/": 10, "/new/": 2})
    assert [str(w["to"]) for w in data["windows"]] == ["2026-10-24", "2026-10-31"]   # 일~토, 못 읽는 옛 주는 뺀다
    last = data["windows"][-1]
    assert (last["existing"], last["new"], last["new_posts"]) == (8, 3, 1) and data["rum"] == 2 and data["rum_prev"] == 2
    days = data["daily"]                                                             # 날짜별 선 (최근 4주)
    assert len(days) == 28 and str(days[-1]["date"]) == "2026-10-31" and (days[-1]["requests"], days[-1]["views"]) == (11, 2)
    assert days[0]["requests"] is None                                               # 보관 기간이 지난 날
    assert next(r for r in data["rows"] if r["slug"] == "new")["first7"] == 9
    text = "\n".join(trend.report_lines(data))
    assert "위장 봇" in text and "새 글 1편 3 vs 바로 전 1편 8" in text and "5일째" in text
    before = len(calls)
    trend.collect(date(2026, 11, 2), posts=[], fetch=fetch, rum=lambda a, b: {})      # 다 찬 주는 쌓아 둔 것을 쓴다
    assert not [c for c in calls[before:] if str(c[0]) == "2026-10-25"]
    assert trend.chart(data, common.log_dir() / "t.png").exists()


REDDIT_TEST_CFG = {"max_per_week": 2, "max_per_community_week": 1, "max_words": 180, "max_age_days": 150, "find_count": 8, "find_weekday": 1, "find_hour": 10,
                   "communities": {"NoMods": {"status": "ask_mods", "note": "운영자 글 금지로 해석"}, "Banned": {"status": "excluded"},
                                   "NoAI": {"status": "unverified", "ai_text": "banned"}}}
REDDIT_POST_TEXT = "Swelling may last 2 days, so ask your doctor first."


def _reddit_env(monkeypatch, **cfg):
    rd = importlib.import_module("pipeline.reddit")
    post = {"key": "fly", "title": "Flying", "url": "https://skinboundkorea.com/fly/",
            "facts": [{"id": "F1", "text": "Swelling may last 2 days.", "url": "https://aad.org/x"}]}
    monkeypatch.setattr(rd, "_live_posts", lambda: [post])
    monkeypatch.setattr(rd, "settings", lambda: {**REDDIT_TEST_CFG, **cfg})
    return rd


def _reddit_answers(rd, monkeypatch, **override):
    answers = {"reddit_answer": {"answerable": True, "body": REDDIT_POST_TEXT, "fact_ids": ["P1:F1", "P9:F9"]},
               "reddit_review": {"ok": True, "issues": [], "ko": "번역"},
               "reddit_facts": {"answerable": True, "fact_ids": ["P1:F1"], "gaps_ko": "비행 시간은 없음"},
               "reddit_light_check": {"remove": [], "related_post": "P1", "ko": "번역"},
               "reddit_research": {"sources": []}, "reddit_research_read": {"facts": []},
               "reddit_brief": {"summary_ko": "시술 뒤 비행 질문", "asks_ko": ["다음 날 비행 가능?"], "covered": [{"fact_id": "P1:F1", "why_ko": "붓기 기간"}],
                                "related_post": "P1", "gaps_ko": ["기내 기압"], "consider_ko": ["의사 확인 권고"], "skip_ko": ""}, **override}
    stages = []
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: (stages.append(stage), (answers[stage], None))[1])
    return answers, stages


def _reddit_items(rd, *pairs):
    state = rd.load()
    for n, (sub, question) in enumerate(pairs, 1):
        rd._add(state, f"https://www.reddit.com/r/{sub}/comments/abc{n}/x/", question, question)
    rd.save(state)


def test_reddit_find_filters_and_unknown_rules_give_facts_only(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    new, new2 = "1zz0000", "1zz0001"                                       # 글 번호로 어림한 나이: 큰 번호 = 새 글
    assert rd.estimated_date("1nm7hfq").year == 2025 and rd.estimated_date("1cx0tpm").year == 2024
    threads = [{"url": f"https://www.reddit.com/r/travelsub/comments/{new}/fly/", "title": "Fly after booster?", "question": "Can I fly the next day?"},
               {"url": f"https://www.reddit.com/r/travelsub/comments/{new2}/x/", "title": "Best clinic in Seoul?", "question": "Which clinic should I go to?"},
               {"url": "https://www.reddit.com/r/Banned/comments/1zz0002/x/", "title": "Flying", "question": "Can I fly?"},
               {"url": "https://example.com/r/travelsub/comments/1zz0003/", "title": "Flying", "question": "Can I fly?"},
               {"url": "https://www.reddit.com/r/travelsub/comments/1cx0tpm/x/", "title": "Old", "question": "Can I fly?"}]
    prompts = []
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: (prompts.append(text), ({"threads": threads}, None))[1])
    message = rd.find()
    assert [i["thread"] for i in rd.load()["items"]] == [new, new2] and "미확인" in message and "Banned" in prompts[0]  # 병원 질문도 후보 (기준으로 답함)
    monkeypatch.setattr(rd.llm, "generate", lambda stage, text: llm.LLMResult(text="NOT FOUND", model="m", stage=stage, grounding_urls=[]))
    _answers, stages = _reddit_answers(rd, monkeypatch)
    item = rd.draft(1)                                                     # 규칙을 모르는 곳: AI 글 없이 사실 정리만
    assert item["status"] == "manual" and item["practice"] and stages == ["reddit_facts"]
    note = rd.paste_messages(item)
    assert len(note) == 1 and "Swelling may last 2 days." in note[0] and "https://aad.org/x" in note[0] and "게시용 아님" in note[0]
    assert rd.load()["subs"]["travelsub"]["research"]["found"] is False   # 못 찾은 것도 기록 (다시 찾으려면 규칙초기화)
    with pytest.raises(rd.RedditError):
        rd.allow("Banned", False)
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("레딧 규칙확인 r/travelsub 링크허용")["args"] == ["pipeline.reddit", "allow", "travelsub", "--links"]
    assert router.parse("레딧 규칙확인 travelsub AI금지")["args"] == ["pipeline.reddit", "allow", "travelsub", "--no-ai"]


def test_reddit_stages_human_read_does_not_override_operator_ban(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    state = rd.load()
    state["subs"]["nomods"] = {"checked": "2026-11-02", "links": True, "source": "human"}   # 예전 "직접 확인" 기록 (r/KoreanBeauty)
    rd.save(state)
    assert rd.standing(rd.load(), "NoMods")["mode"] == "ask_mods"           # 원문 확인만으로는 문의 필요가 안 풀린다
    rd.allow("NoMods", True)
    assert rd.standing(rd.load(), "NoMods")["mode"] == "ask_mods"
    assert "1" not in rd.asked("NoMods").split("보냄")[0] and rd.load()["subs"]["nomods"]["asked"]
    rd.mods("NoMods", "allowed", links=True, note="모드메일")
    st = rd.standing(rd.load(), "NoMods")
    assert st["mode"] == "active" and st["writer"] == "post" and st["links"]
    rd.allow("NoAI", False)
    assert rd.standing(rd.load(), "NoAI")["mode"] == "manual"               # AI 글 금지는 원문 확인으로 안 풀린다
    rd.mods("NoAI", "refused")
    assert rd.standing(rd.load(), "NoAI")["mode"] == "excluded"
    rd.allow("fresh", False, no_ai=True)
    assert rd.standing(rd.load(), "fresh")["mode"] == "manual"
    state = rd.load()
    state["subs"]["fresh"]["read"] = "2025-01-01"
    assert any("다시 확인" in w for w in rd.standing(state, "fresh")["why"])
    rd.reset("fresh")
    assert "fresh" not in rd.load()["subs"]
    message = rd.communities_message()
    assert "r/NoMods  AI ? · 링크 ○ · 시술 ○ → 활동" in message and "r/NoAI  AI ✕ · 링크 ? · 시술 ○ → 제외" in message


def test_reddit_draft_makes_paste_only_message_and_limits(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("testsub", "Can I fly the next day?"), ("testsub", "Can I fly?"), ("othersub", "Can I fly?"), ("thirdsub", "Can I fly?"))
    rd.allow("testsub", False)
    answers, _stages = _reddit_answers(rd, monkeypatch)
    item = rd.draft(1)
    assert item["status"] == "ready" and not item["practice"] and rd.DISCLOSURE in item["paste"] and "skinboundkorea" not in item["paste"]
    meta, paste = rd.paste_messages(item)
    assert paste == item["paste"] and item["url"] in meta and "번역" in meta and "aad.org" not in meta  # 출처 나열 없음 (2026-11-05)
    rd.allow("testsub", True)
    assert "https://skinboundkorea.com/fly/" in rd.draft(1)["paste"]        # 허용한 곳만 링크

    answers["reddit_answer"]["body"] = "It is guaranteed safe, 99 days."     # 규칙에 걸리면 붙여넣을 글이 없다
    item = rd.draft(1)
    assert item["status"] == "blocked" and not item["paste"] and len(rd.paste_messages(item)) == 1
    answers["reddit_answer"]["body"] = REDDIT_POST_TEXT
    answers["reddit_review"] = {"ok": False, "issues": [{"problem": "과장"}], "ko": ""}
    prompts = []
    real = rd.llm.generate_json
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: (prompts.append(text) if stage == "reddit_answer" else None, real(stage, text))[1])
    assert rd.draft(1)["problems"] == ["과장"] and len(prompts) == 2 and "과장" in prompts[1]   # 지적을 주고 한 번 더
    answers["reddit_review"] = {"ok": True, "issues": [], "ko": "번역"}
    rd.draft(1)
    item_state = rd.load()
    rd._item(item_state, 1)["paste"] = "tampered"
    with pytest.raises(rd.RedditError):
        rd.paste_messages(rd._item(item_state, 1))                           # 만든 뒤 바뀐 본문은 보내지 않는다

    assert "기준 밖" not in rd.done(1, "https://www.reddit.com/r/testsub/comments/abc1/x/c1/")
    with pytest.raises(rd.RedditError):
        rd.done(2, "https://evil.example/x/")
    with pytest.raises(rd.RedditError) as e:
        rd.draft(2)                                                          # 커뮤니티당 주 1개
    assert "r/testsub" in str(e.value)
    rd.allow("othersub", False)
    rd.draft(3)
    rd.done(3, "https://www.reddit.com/r/othersub/comments/abc3/x/c1/")
    rd.allow("thirdsub", False)
    with pytest.raises(rd.RedditError) as e:
        rd.draft(4)                                                          # 전체 주 2개
    assert "최근 7일 게시가 2개" in str(e.value)


def test_reddit_practice_draft_is_not_for_posting(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("NoMods", "Can I fly the next day?"), ("testsub", "Can I fly?"))
    _reddit_answers(rd, monkeypatch)
    item = rd.draft(1)                                                       # 문의 필요: 연습 초안 (한도와 무관)
    assert item["status"] == "ready" and item["practice"] and "http" not in item["paste"]
    message = rd.paste_messages(item)
    assert len(message) == 1 and "게시용 아님" in message[0] and REDDIT_POST_TEXT in message[0]
    assert "기준 밖" in rd.done(1, "https://www.reddit.com/r/NoMods/comments/abc1/x/c1/") and rd._item(rd.load(), 1)["outside_standard"]

    rd.allow("testsub", False)
    item = rd.draft(2)
    assert len(rd.paste_messages(item)) == 2
    rd.reset("testsub")                                                      # 만든 뒤 기준이 바뀌면 붙여넣기 글을 보내지 않는다
    assert len(rd.paste_messages(rd._item(rd.load(), 2))) == 1


def test_reddit_ai_banned_community_gets_facts_and_checks_operator_text(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("NoAI", "Can I fly the next day?"))
    rd.allow("NoAI", True)
    answers, stages = _reddit_answers(rd, monkeypatch)
    for item in (rd.draft(1), rd.draft(1, "비행 이야기")):                   # 초안도 방향 영작도 AI 글이라 사실 정리로
        assert item["status"] == "manual" and not item["practice"]
    assert "reddit_answer" not in stages and "reddit_direct" not in stages
    note = rd.paste_messages(rd._item(rd.load(), 1))[0]
    assert "Swelling may last 2 days." in note and "검사:" in note and "비행 시간은 없음" in note

    item = rd.check(1, "I'd recommend Re2O for this.")                    # 남는 내용이 없으면 붙여넣을 글 없음
    assert item["status"] == "blocked" and "Re2O" in item["removed"][0]["sentence"] and "검사:" in rd.paste_messages(item)[0]

    text = ("I flew home soon after and it was fine for me. Swelling can last a while, so ask your doctor. "
            "This clinic in Gangnam is the best, call them today. Ice the area all night long.")
    answers["reddit_light_check"] = {"remove": [{"sentence": "Ice the area all night long.", "why": "잘못된 사후관리"},
                                                {"sentence": "Not in the reply.", "why": "x"}], "related_post": "P1", "ko": "번역"}
    item = rd.check(1, text)                                                 # 고쳐 쓰지 않고 문장만 뺀다. 못 찾은 문장은 사람에게
    assert item["status"] == "blocked" and any("Not in the reply" in p for p in item["problems"])
    answers["reddit_light_check"]["remove"] = answers["reddit_light_check"]["remove"][:1]
    item = rd.check(1, text)
    assert item["status"] == "ready" and item["written_by"] == "operator"
    assert item["body"] == "I flew home soon after and it was fine for me. Swelling can last a while, so ask your doctor."
    assert {r["sentence"] for r in item["removed"]} == {"This clinic in Gangnam is the best, call them today.", "Ice the area all night long."}
    assert item["paste"].endswith(rd.DISCLOSURE_OPERATOR) and "AI-assisted" not in item["paste"]
    assert "https://skinboundkorea.com/fly/" in item["paste"] and len(rd.paste_messages(item)) == 2   # 링크 허용 기록 → 관련 글 링크
    assert "뺀 문장" in rd.paste_messages(item)[0] and "Gangnam" in rd.paste_messages(item)[0]
    answers["reddit_light_check"]["remove"] = []
    item = rd.check(1, "Swelling can last 2 days. Avoid saunas for two weeks. Use it twice daily. Swelling can last a while, so ask your doctor first.")
    assert item["body"] == "Swelling can last a while, so ask your doctor first." and len(item["removed"]) == 3   # 숫자 든 문장은 뺀다
    assert all("숫자" in r["why"] for r in item["removed"])
    item = rd.check(1, "I got Rejuran and loved my results. Swelling can last a while, so ask your doctor.")
    assert item["status"] == "ready" and item["removed"]                     # 시술 경험담만 뺀다
    assert not rd.check(1, "I tried a mild sunscreen and my skin liked it. Swelling can last a while, ask your doctor.")["removed"]
    with pytest.raises(rd.RedditError) as e:                                 # 번역 허용 기록이 없으면 한국어 글은 번역하지 않는다
        rd.check(1, "붓기는 한동안 갈 수 있으니 의사에게 물어보세요.")
    assert "번역허용" in str(e.value)
    rd.allow("NoAI", False)                                                  # 링크 허용 확인이 없으면 안내 메시지에만
    item = rd.check(1, "Swelling can last a while, so ask your doctor before flying.")
    assert "http" not in item["paste"] and "관련 글: https://skinboundkorea.com/fly/" in rd.paste_messages(item)[0]
    monkeypatch.setattr(rd, "settings", lambda: {**REDDIT_TEST_CFG, "disclosure_ai_label": "always"})
    assert "AI-assisted" in rd.check(1, "Swelling can last a while, so ask your doctor about it.")["paste"]
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("레딧 1 사실")["args"] == ["pipeline.reddit", "facts", "1"]
    assert router.parse("레딧 1 검사: - Swelling may last.")["args"] == ["pipeline.reddit", "check", "1", "--", "- Swelling may last."]
    assert router.split_commands("레딧 1 검사: First line.\nSecond line.") == ["레딧 1 검사: First line.\nSecond line."]


def test_reddit_records_stop_conditions_and_report(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("testsub", "Can I fly?"), ("testsub", "Can I fly 2?"), ("othersub", "Can I fly?"), ("othersub", "Can I fly 2?"))
    for sub in ("testsub", "othersub"):
        rd.allow(sub, False)
    _reddit_answers(rd, monkeypatch)
    rd.draft(1)
    rd.done(1, "https://www.reddit.com/r/testsub/comments/abc1/x/c1/")
    assert any("반응 기록" not in x for x in rd.report_lines()) and "게시 1" in rd.report_lines()[0]
    assert "삭제" in rd.removed(1, "스팸")                                   # 삭제 → 그 커뮤니티 정지
    assert rd.standing(rd.load(), "testsub")["mode"] == "stopped"
    with pytest.raises(rd.RedditError):
        rd.draft(2)
    with pytest.raises(rd.RedditError):
        rd.allow("testsub", False)                                           # 정지는 원문 확인으로 못 푼다
    assert rd._add(rd.load(), "https://www.reddit.com/r/testsub/comments/zzz9/x/", "Fly?", "Fly?") is None
    rd.resume("testsub")
    assert rd.standing(rd.load(), "testsub")["mode"] == "unverified"         # 재개하면 원문 확인부터 다시

    state = rd.load()                                                        # 같은 커뮤니티 연속 2개 0점 이하 → 정지
    for n, day in ((3, "2026-10-01"), (4, "2026-10-02")):
        rd._item(state, n).update(status="posted", done_at=f"{day}T10:00:00+09:00")
    rd.save(state)
    assert "멈췄" not in rd.react(3, 0, 1)
    assert "멈췄" in rd.react(4, -1)
    assert rd.standing(rd.load(), "othersub")["mode"] == "stopped"
    with pytest.raises(rd.RedditError):
        rd.react(2, 3)                                                       # 게시 안 한 글

    rd.warn("all", "계정 제한")                                              # 경고 → 전체 정지
    assert rd.standing(rd.load(), "anything")["mode"] == "paused"
    assert "정지" in rd.find() and rd.weekly_message(datetime(2026, 11, 3, 11)) == ""
    lines = "\n".join(rd.report_lines())
    assert "전체 정지" in lines and "r/othersub" in lines and "삭제 누적 1" in lines
    rd.resume("전체")
    assert rd.standing(rd.load(), "anything")["mode"] == "unverified"
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("레딧 3 반응 5 답글 2")["args"] == ["pipeline.reddit", "react", "3", "5", "--replies", "2"]
    assert router.parse("레딧 3 삭제됨 스팸")["args"] == ["pipeline.reddit", "removed", "3", "--note", "스팸"]
    assert router.parse("레딧 경고 전체 계정 제한")["args"] == ["pipeline.reddit", "warn", "all", "--note", "계정 제한"]
    assert router.parse("레딧 재개 testsub")["args"] == ["pipeline.reddit", "resume", "testsub"]
    assert router.parse("레딧 운영진답변 NoMods 허용 링크허용 메일 답장")["args"] == [
        "pipeline.reddit", "mods", "NoMods", "allowed", "--links", "--note", "메일 답장"]
    assert router.parse("레딧 문의 NoMods")["args"] == ["pipeline.reddit", "asked", "NoMods"]
    assert router.parse("레딧 기준")["args"] == ["pipeline.reddit", "communities"] and router._read_only("레딧 기준")


def test_reddit_shared_link_asks_for_text_then_drafts(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    router = importlib.import_module("pipeline.telegram_router")
    link = "https://www.reddit.com/r/SomeBeauty/s/r9B5i7yHB3"
    assert router._reddit_request(link) == ["pipeline.reddit", "want", link, ""]
    assert router._reddit_request(f"{link}?utm_source=share 비행 질문") == ["pipeline.reddit", "want", link, "비행 질문"]
    assert router._reddit_request("레딧 1 완료 https://www.reddit.com/r/a/comments/b/c/") is None
    assert router._reddit_request("언급 추가 커뮤니티 Reddit https://www.reddit.com/r/a/comments/b/c/") is None
    assert "붙여 넣어" in rd.want(link) and rd.waiting_url() == link
    assert router._reddit_request("Can I fly after this?") == ["pipeline.reddit", "want", link, "Can I fly after this?"]
    assert router._reddit_request("1 승인") is None                          # 정해진 명령은 그대로
    real_brief = rd.brief
    monkeypatch.setattr(rd, "brief", lambda n: (_ for _ in ()).throw(rd.RedditError("정리 실패")))
    assert "정리 실패" in rd.want(link, "Can I fly after this?") and not rd.waiting_url()
    assert rd.load()["items"][0]["wanted"] and "정리 실패" in rd.want("https://www.reddit.com/r/SomeBeauty/s/other", "Which clinic is best?")  # 병원 질문도 정리한다
    monkeypatch.setattr(rd, "brief", real_brief)          # monkeypatch.undo() 는 임시 content 폴더 설정까지 풀어 실제 state.json 에 쓴다
    _answers, stages = _reddit_answers(rd, monkeypatch)
    sent = []
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda m, target=None: sent.append(m) or True)
    assert rd.want(link, "Can I fly after this?") == "✅ 보냈습니다"                 # 정리는 커뮤니티 단계와 상관없이
    assert rd.load()["items"][0]["status"] == "briefed" and stages == ["reddit_brief"]  # 규칙 모르는 곳은 초안 없음
    assert "직접 써서" in sent[0] and "초안은 만들지 않았습니다" in sent[1] and "미확인" in sent[1]   # 초안이 없으면 이유를 알린다


def test_reddit_brief_then_draft_in_active_community(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    rd.allow("KoreaPlasticSurgery", False)                                   # 활동 단계 (AI 글 허용)
    answers, stages = _reddit_answers(rd, monkeypatch)
    sent = []
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda m, target=None: sent.append(m) or True)
    link = "https://www.reddit.com/r/KoreaPlasticSurgery/comments/1zz0000/fly/"
    assert rd.want(link, "Can I fly the next day after a skin booster?") == "✅ 보냈습니다"
    assert stages == ["reddit_brief", "reddit_research", "reddit_answer", "reddit_review"]
    item = rd.load()["items"][0]
    assert item["status"] == "ready" and item["brief"]["summary"] and rd.DISCLOSURE in item["paste"]   # AI 초안 = AI-assisted 표시
    assert len(sent) == 4 and "이어서 조사·초안" in sent[0] and "찾지 못해" in sent[1] and sent[3] == item["paste"] and "레딧 1 방향:" in sent[2]
    answers["reddit_answer"] = {"answerable": False, "reason": "사실 없음"}            # 초안이 막혀도 정리는 그대로 가고 이유를 알린다
    sent.clear()
    rd.want("https://www.reddit.com/r/KoreaPlasticSurgery/comments/1zz0001/x/", "What should I pack for Seoul?")
    assert len(sent) == 3 and "레딧 2 검사:" in sent[2]
    answers["reddit_brief"] = {**answers["reddit_brief"], "skip_ko": "병원 추천 요청"}   # 답하지 말라는 정리면 초안 없음
    stages.clear()
    rd.want("https://www.reddit.com/r/KoreaPlasticSurgery/comments/1zz0002/x/", "Where should I get a booster?")
    assert stages == ["reddit_brief"]
    monkeypatch.setattr(rd, "settings", lambda: {**REDDIT_TEST_CFG, "auto_draft": False})
    stages.clear()
    rd.want("https://www.reddit.com/r/KoreaPlasticSurgery/comments/1zz0003/x/", "Can I sauna after a booster?")
    assert stages == ["reddit_brief"]


def test_reddit_direction_keeps_opinion_but_blocks_treatment_promotion(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("testsub", "What 3 products should I buy in Korea?"))
    rd.allow("testsub", True)
    answers, stages = _reddit_answers(rd, monkeypatch, reddit_direct={"answerable": True, "body": "Personally I'd look for a mild sunscreen and a simple moisturizer.", "fact_ids": []})
    item = rd.draft(1, "선크림과 보습제를 말해줘")
    assert item["status"] == "ready" and stages[0] == "reddit_direct" and rd.DISCLOSURE in item["paste"]
    assert "http" not in item["paste"]                                       # 근거 글이 없으면 링크도 없다
    answers["reddit_direct"] = {"answerable": True, "body": "I'd recommend Re2O, and filler if you need it.", "fact_ids": []}
    item = rd.draft(1, "리투오를 추천")
    assert item["status"] == "blocked" and not item["paste"] and any("추천" in p for p in item["problems"])
    answers["reddit_direct"] = {"answerable": False, "reason": "시술 추천은 쓰지 않습니다"}
    assert "시술 추천" in rd.draft(1, "리투오를 추천")["problems"][0]
    assert importlib.import_module("pipeline.telegram_router").parse("레딧 1 방향: 선크림 이야기")["args"] == ["pipeline.reddit", "direct", "1", "선크림 이야기"]


def test_reddit_reads_unknown_rules_only_with_search_evidence(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("TravelBeauty", "Can I fly the next day?"), ("skincare", "Can I fly?"))
    grounded = llm.LLMResult(text="rules", model="m", stage="reddit_rules", grounding_urls=[{"url": "https://reddit.com/x", "title": "reddit.com"}])
    plain = llm.LLMResult(text="rules", model="m", stage="reddit_rules", grounding_urls=[])
    search = [grounded]
    monkeypatch.setattr(rd.llm, "generate", lambda stage, text: search[0])
    rules = {"found": True, "rules_ko": ["친절"], "source_url": "https://reddit.com/r/x/about/rules", "self_promotion": "limited", "ai_text": "unknown"}
    answers, stages = _reddit_answers(rd, monkeypatch, reddit_rules_extract=rules)
    item = rd.draft(1)                                                       # AI 가 찾은 규칙만으로는 연습 초안
    assert item["status"] == "ready" and item["practice"] and "http" not in item["paste"]
    assert rd.standing(rd.load(), "TravelBeauty")["mode"] == "unverified"
    rd.allow("TravelBeauty", True)
    assert "친절" in rd.paste_messages(rd.draft(1))[0]                       # 원문 확인 뒤 게시용, AI 요약 규칙도 같이

    for change, mode in (({"self_promotion": "banned"}, "ask_mods"), ({"operators_banned": True}, "ask_mods"), ({"ai_text": "banned"}, "unverified")):
        rd.reset("skincare")
        answers["reddit_rules_extract"] = {**rules, **change}
        item = rd.draft(2)
        assert rd.standing(rd.load(), "skincare")["mode"] == mode
        assert item["status"] == ("manual" if "ai_text" in change else "ready") and item["practice"]
    rd.mods("skincare", "allowed")
    assert rd.standing(rd.load(), "skincare")["mode"] == "manual"            # 허락돼도 AI 글 금지면 직접 작성

    rd.reset("skincare")
    search[0] = plain                                                        # 검색 근거 없는 답은 믿지 않는다
    stages.clear()
    assert rd.draft(2)["status"] == "manual" and "reddit_rules_extract" not in stages


def test_reddit_weekly_find_runs_once_a_week(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: ({"threads": []}, None))
    monkeypatch.setattr(rd.llm, "generate", lambda stage, text: llm.LLMResult(text="x", model="m", stage=stage, grounding_urls=[]))
    tuesday = datetime(2026, 11, 3, 11)
    first = rd.weekly_message(tuesday)
    assert "규칙 주간 조사" in first and "후보" in first and rd.weekly_message(tuesday) == ""   # 주 1회: 규칙 조사 → 후보
    assert rd.weekly_message(datetime(2026, 11, 4, 11)) == ""
    monkeypatch.setattr(rd, "settings", lambda: {**REDDIT_TEST_CFG, "weekly_find": False})
    assert rd.weekly_message(datetime(2026, 11, 10, 11)) == ""                   # 끄면 화요일에도 안 찾는다 (2026-11-09)


def test_reddit_real_config_sets_initial_stages(env):
    rd = importlib.import_module("pipeline.reddit")
    state = rd.load()
    stages = {sub: rd.standing(state, sub) for sub in ("KoreanBeauty", "KoreaTravelBeauty", "koreatravel", "SkincareAddiction", "PlasticSurgery")}
    assert {k: v["mode"] for k, v in stages.items()} == {"KoreanBeauty": "ask_mods", "KoreaTravelBeauty": "ask_mods", "koreatravel": "excluded",
                                                        "SkincareAddiction": "unverified", "PlasticSurgery": "excluded"}
    assert stages["KoreaTravelBeauty"]["writer"] == "facts" and stages["SkincareAddiction"]["writer"] == "facts"
    assert not [s for s in stages.values() if s["writer"] == "post"]          # 2026-11-02: 바로 게시할 수 있는 곳 없음
    assert rd.standing(state, "SeoulPlasticSurgery")["writer"] == "facts"      # 단계만 있고 조사 없는 곳은 규칙을 모르는 곳
    assert rd.standing(state, "AsianBeauty")["mode"] == "excluded"               # 원문 확인: AI·시술 주제 금지
    assert rd.check_marks(state, "AsianBeauty") == {"AI": "✕", "링크": "△", "시술": "✕"}
    assert rd.OPERATOR_LINE in rd.DISCLOSURE and rd.OPERATOR_LINE in rd.DISCLOSURE_OPERATOR


def test_reddit_korean_text_uses_machine_translation_where_allowed(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    mt = importlib.import_module("pipeline.machine_translate")
    assert mt.is_korean("붓기는 한동안 갈 수 있어요. Rejuran 후에") and not mt.is_korean("Swelling may last. 한국")
    _reddit_items(rd, ("NoAI", "Can I fly the next day?"))
    rd.allow("NoAI", False, mt=True)
    _reddit_answers(rd, monkeypatch)
    calls = []
    monkeypatch.setattr(mt, "_translator", lambda text: (calls.append(text), "Swelling can last a while, so ask your doctor. It lasts 3 days.")[1])
    item = rd.check(1, "붓기는 한동안 갈 수 있으니 의사에게 물어보세요. 3일 정도 가요.")
    assert calls and item["translated"] and item["original"].startswith("붓기는")
    assert item["body"] == "Swelling can last a while, so ask your doctor."             # 번역 뒤에도 숫자 문장은 뺀다
    assert rd.TRANSLATED_LINE in item["paste"] and rd.OPERATOR_LINE in item["paste"] and "AI-assisted" not in item["paste"]
    assert "Google 번역" in rd.paste_messages(item)[0]
    monkeypatch.setattr(mt, "_translator", None)
    monkeypatch.delenv("GOOGLE_TRANSLATE_API_KEY", raising=False)
    with pytest.raises(rd.RedditError) as e:
        rd.check(1, "붓기는 한동안 갈 수 있어요.")
    assert "GOOGLE_TRANSLATE_API_KEY" in str(e.value)
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("레딧 운영진답변 NoAI 허용 번역허용")["args"] == ["pipeline.reddit", "mods", "NoAI", "allowed", "--mt"]


def test_reddit_weekly_rules_research_reports_changes(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("testsub", "Can I fly?"))
    rd.allow("testsub", False)
    grounded = llm.LLMResult(text="rules", model="m", stage="reddit_rules", grounding_urls=[{"url": "https://reddit.com/r/testsub/about/rules", "title": "r"}])
    monkeypatch.setattr(rd.llm, "generate", lambda stage, text: grounded)
    rules = {"found": True, "rules_ko": ["친절"], "self_promotion": "limited", "ai_text": "unknown", "links": "banned"}
    answers, stages = _reddit_answers(rd, monkeypatch, reddit_rules_extract=rules)
    lines = rd.refresh_rules()                                               # 설정 커뮤니티(제외 빼고) + 기록된 커뮤니티 전부
    assert {line.split(":")[0] for line in lines} == {"r/NoMods", "r/NoAI", "r/testsub"}
    assert rd.refresh_rules() == [] and stages.count("reddit_rules_extract") == 3   # 7일 안에는 다시 안 본다
    answers["reddit_rules_extract"] = {**rules, "links": "allowed"}
    lines = rd.refresh_rules(force=True)
    assert any(line.startswith("r/testsub: 링크 금지→허용") for line in lines)
    st = rd.standing(rd.load(), "testsub")
    assert not st["links"] and rd.check_marks(rd.load(), "testsub")["링크"] == "○"   # 조사 결과는 표시만, 링크는 운영자가 켤 때만
    item = rd.check(1, "Swelling can last a while, so ask your doctor before flying.")
    assert "http" not in item["paste"] and "링크허용" in rd.paste_messages(item)[0]
    rd.allow("testsub", True)
    assert "https://skinboundkorea.com/fly/" in rd.check(1, "Swelling can last a while, so ask your doctor before flying.")["paste"]
    answers["reddit_rules_extract"] = {**rules, "operators_banned": True, "links": "allowed"}
    assert any("단계 활동→문의 필요" in line for line in rd.refresh_rules(force=True))   # 더 엄격해지면 바로 반영
    monkeypatch.setattr(rd.llm, "generate", lambda stage, text: llm.LLMResult(text="x", model="m", stage=stage, grounding_urls=[]))
    rd.refresh_rules(force=True)                                             # 못 찾으면 전 조사를 지우지 않는다
    assert rd.load()["subs"]["testsub"]["research"]["found"] and rd.load()["subs"]["testsub"]["research"]["refresh_failed"]
    assert importlib.import_module("pipeline.telegram_router").parse("레딧 규칙 조사")["args"] == ["pipeline.reddit", "rules", "--force"]


def test_reddit_treatment_topic_ban_uses_skincare_posts_only(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    posts = [{"key": "fly", "title": "Flying", "url": "https://skinboundkorea.com/fly/", "skincare": False,
              "facts": [{"id": "F1", "text": "Swelling may last after a booster.", "url": "https://aad.org/x"}]},
             {"key": "spf", "title": "Sunscreen", "url": "https://skinboundkorea.com/spf/", "skincare": True,
              "facts": [{"id": "F1", "text": "Reapply sunscreen when outdoors.", "url": "https://fda.gov/x"}]}]
    monkeypatch.setattr(rd, "_live_posts", lambda: posts)
    _reddit_items(rd, ("beautysub", "Sunscreen for Seoul trip?"))
    rd.allow("beautysub", True, no_treatments=True)
    st = rd.standing(rd.load(), "beautysub")
    assert st["treatments_banned"] and rd.check_marks(rd.load(), "beautysub") == {"AI": "?", "링크": "○", "시술": "✕"}
    prompts = []
    answers, _stages = _reddit_answers(rd, monkeypatch, reddit_answer={"answerable": True, "body": "Reapply sunscreen when you are outdoors.", "fact_ids": ["P1:F1"]})
    real = rd.llm.generate_json
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: (prompts.append(text), real(stage, text))[1])
    item = rd.draft(1)
    assert item["status"] == "ready" and "Sunscreen" in prompts[0] and "Flying" not in prompts[0]    # 화장품 글만 근거
    item = rd.check(1, "Reapply sunscreen when you are outdoors in Seoul. A skin booster procedure needs downtime.")
    assert item["body"] == "Reapply sunscreen when you are outdoors in Seoul." and "시술 주제 금지" in item["removed"][0]["why"]
    monkeypatch.setattr(rd, "_live_posts", lambda: posts[:1])
    with pytest.raises(rd.RedditError) as e:
        rd.draft(1)
    assert "화장품 글" in str(e.value)
    assert importlib.import_module("pipeline.telegram_router").parse("레딧 규칙확인 beautysub AI금지 시술금지")["args"] == [
        "pipeline.reddit", "allow", "beautysub", "--no-ai", "--no-treatments"]
    assert "AI 글 · 링크 · 시술 주제" in rd.communities_message()


def test_reddit_focus_limits_search_and_rules_research(env, monkeypatch):
    rd = _reddit_env(monkeypatch, focus=["KoreaPlasticSurgery", "CosmeticSurgery"])
    threads = [{"url": "https://www.reddit.com/r/KoreaPlasticSurgery/comments/1zz0000/fly/", "title": "Fly?", "question": "Can I fly after a booster?"},
               {"url": "https://www.reddit.com/r/SeoulPlasticSurgery/comments/1zz0001/fly/", "title": "Fly?", "question": "Can I fly?"},
               {"url": "https://www.reddit.com/r/cosmeticsurgery/comments/1zz0002/x/", "title": "Downtime?", "question": "How long is downtime?"}]
    prompts = []
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: (prompts.append(text), ({"threads": threads}, None))[1])
    rd.find()
    assert [i["sub"] for i in rd.load()["items"]] == ["KoreaPlasticSurgery", "cosmeticsurgery"]      # 보는 곳 밖은 버림
    assert "r/KoreaPlasticSurgery, r/CosmeticSurgery" in prompts[0]
    researched = []
    monkeypatch.setattr(rd, "look_up_rules", lambda sub: (researched.append(sub), {"found": False, "checked": "2026-11-03"})[1])
    rd.refresh_rules(force=True)
    assert researched == ["KoreaPlasticSurgery", "CosmeticSurgery"]                                  # 규칙 조사도 보는 곳만
    message = rd.communities_message()
    assert message.splitlines()[1].startswith("★ r/") and "★ = 보는 커뮤니티" in message


def test_reddit_brief_is_private_and_ignores_community_stage(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    _reddit_items(rd, ("koreatravel", "Can I fly the next day?"))
    state = rd.load()                                                        # 제외 커뮤니티 글도 운영자용 정리는 만든다
    rd._add(state, "https://www.reddit.com/r/Banned/comments/abc9/x/", "Fly?", "Can I fly the next day?", any_sub=True)
    rd.save(state)
    answers, stages = _reddit_answers(rd, monkeypatch)
    item = rd.brief(2)
    assert stages == ["reddit_brief"] and item["status"] == "briefed"
    message = rd.paste_messages(item)
    assert len(message) == 1
    text = message[0]
    for part in ("시술 뒤 비행 질문", "붓기 기간", "https://skinboundkorea.com/fly/", "기내 기압", "의사 확인 권고", "레딧 2 검사:", "제외"):
        assert part in text, part
    answers["reddit_brief"] = {**answers["reddit_brief"], "covered": [{"fact_id": "P9:F9", "why_ko": "없는 사실"}], "skip_ko": "병원 추천 요청"}
    text = rd.paste_messages(rd.brief(2))[0]
    assert "없는 사실" not in text and "답하지 않는 게 좋습니다" in text   # 목록에 없는 사실 번호는 버린다
    assert "정리됨" in rd.list_message()
    assert importlib.import_module("pipeline.telegram_router").parse("레딧 2 정리")["args"] == ["pipeline.reddit", "brief", "2"]


def test_reddit_room_pasted_text_and_claude_context(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    router = importlib.import_module("pipeline.telegram_router")
    _answers, stages = _reddit_answers(rd, monkeypatch)
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda m, target=None: True)
    pasted = "r/KoreaPlasticSurgery\nFlying home after skin booster in Seoul?\n" + "I had a skin booster in Gangnam and my flight is the next morning. " * 3
    monkeypatch.delenv("SKIN_REDDIT_DELIVER", raising=False)
    assert router._reddit_request(pasted) is None                              # 방을 나누지 않으면 붙여 넣은 글로 보지 않는다
    monkeypatch.setenv("SKIN_REDDIT_DELIVER", "telegram:-1009")
    monkeypatch.setenv("SKIN_TG_ORIGIN", "telegram:-1009")
    assert router._reddit_request(pasted) == ["pipeline.reddit", "want-text", "--", pasted.strip()]
    assert router._reddit_request("왜 정리가 안 와?") is None                     # 짧은 말은 Claude 대화로
    assert rd.want_text(pasted) == "✅ 보냈습니다" and stages == ["reddit_brief"]
    item = rd.load()["items"][0]
    assert item["sub"] == "KoreaPlasticSurgery" and item["url"] == "" and item["status"] == "briefed"
    assert item["title"] == "Flying home after skin booster in Seoul?"
    rd.want_text(pasted)
    assert len(rd.load()["items"]) == 1                                         # 같은 글은 한 번만
    rd.want_text("No subreddit named here. " * 8)
    assert rd._item(rd.load(), 2)["sub"] == "unknown" and "커뮤니티 KoreaSeoulBeauty" in rd.brief_message(rd._item(rd.load(), 2))
    assert router.parse("레딧 2 커뮤니티 r/CosmeticSurgery")["args"] == ["pipeline.reddit", "set-sub", "2", "CosmeticSurgery"]
    rd.set_sub(2, "CosmeticSurgery")
    assert rd._item(rd.load(), 2)["sub"] == "CosmeticSurgery"
    assert rd.want_text("Which clinic is best for skin boosters in Seoul? " * 4) == "✅ 보냈습니다"           # 병원 질문도 정리 (이름 없이 기준으로)

    seen = {}
    monkeypatch.setattr(router, "run", lambda args: f"[{args[1]}]")
    monkeypatch.setattr(router.llm, "generate_json", lambda stage, text: (seen.update(text=text), ({"reply": "답", "commands": []}, None))[1])
    router.chat("2번 왜 아직 안 됐어?")
    assert "[Reddit 방 명령어]" in seen["text"] and "[list]" in seen["text"] and "[communities]" in seen["text"]
    assert "reddit state.json" in seen["text"] and "검수 목록" not in seen["text"].split("COMMANDS:")[1].split("CURRENT STATUS:")[0]


def test_reddit_rules_are_separate_and_clinic_questions_get_criteria(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    rules = common.read_prompt("_reddit_rules")
    assert "clinic" in rules and "medicalkorea.or.kr" in rules and "how do I choose" in rules
    for name in ("reddit_answer", "reddit_brief", "reddit_direct", "reddit_facts"):        # 블로그 규칙 대신 Reddit 규칙
        text = rd.prompt(name, subreddit="s", title="t", question="q", facts="f", direction="d")
        assert "REDDIT RULES" in text and "Olive Young" not in text, name
    for text in ("Which clinic is best for skin boosters in Seoul?", "Need Korean skin clinic recs", "Any good derms in Gangnam?",
                 "How do I choose a clinic for Rejuran? Any red flags?", "Tips for choosing a dermatologist in Seoul"):
        assert rd.clinic_question(text), text                                    # 병원 질문은 거르지 않고 기준으로 답한다
    assert not rd.clinic_question("What did your doctor say about flying?")
    assert "Answer any question" in rules and "do not rank them or end with a pick" in rules
    rd.allow("KoreaSeoulBeauty", False)
    answers, stages = _reddit_answers(rd, monkeypatch, reddit_answer={"answerable": True, "fact_ids": [],
        "body": "Check that the clinic is on Medical Korea's registered list, and ask for a written quote before paying. Your doctor can confirm what suits you."})
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda m, target=None: True)
    rd.want("https://www.reddit.com/r/KoreaSeoulBeauty/comments/1zz0000/x/", "How do I choose a clinic for skin boosters? Any red flags?")
    assert rd.load()["items"][0]["status"] == "ready"                            # 기준 답변은 사실 번호 없이도 된다


def test_reddit_research_step_finds_sources_and_keeps_only_quoted_facts(env, monkeypatch):
    rd = _reddit_env(monkeypatch)
    rd.allow("KoreaSeoulBeauty", False)
    page = "Rejuran is a polynucleotide injection. Mild swelling and redness may last a few days after treatment. " * 8
    pages = {"https://pubmed.ncbi.nlm.nih.gov/123/": (200, page), "https://www.seoulskinclinic.com/rejuran": (200, page)}
    fetched = []
    web.set_fetcher(lambda url: (fetched.append(url), pages.get(url, (0, "")))[1])
    try:
        answers, stages = _reddit_answers(rd, monkeypatch,
            reddit_research={"sources": [{"url": "https://pubmed.ncbi.nlm.nih.gov/123/", "title": "Review"},
                                         {"url": "https://www.seoulskinclinic.com/rejuran", "title": "Clinic"}]},
            reddit_research_read={"facts": [
                {"id": "F1", "text": "Mild swelling and redness may last a few days after Rejuran.", "source": "S1",
                 "quote": "Mild swelling and redness may last a few days after treatment."},
                {"id": "F2", "text": "Rejuran is painless.", "source": "S1", "quote": "Rejuran is painless."}], "summary_ko": ["리쥬란: 주사 뒤 붓기·붉어짐이 며칠 갈 수 있음"], "missing_ko": ["Prime 통증 비교는 병원 홍보 자료뿐"]},
            reddit_answer={"answerable": True, "fact_ids": ["R:F1"], "body": "Mild swelling and redness may last a few days after Rejuran, so ask your doctor what applies to you."})
        sent = []
        monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda m, target=None: sent.append(m) or True)
        rd.want("https://www.reddit.com/r/KoreaSeoulBeauty/comments/1zz0000/x/", "Rejuran or Juvelook for my first trip? How long is the swelling?")
    finally:
        web.set_fetcher(None)
    item = rd.load()["items"][0]
    assert stages == ["reddit_brief", "reddit_research", "reddit_research_read", "reddit_research", "reddit_answer", "reddit_review"]  # 빈 부분은 한 번 더 찾는다
    router = importlib.import_module("pipeline.telegram_router")
    seen = {}
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: (seen.update(k), subprocess.CompletedProcess(a, 0, "ok", ""))[1])
    router.run(["pipeline.reddit", "want", "x", "y"])
    assert seen["timeout"] == router.LONG_RUN_TIMEOUT > router.RUN_TIMEOUT                   # 정리→조사→초안은 10분을 넘길 수 있다
    assert "https://www.seoulskinclinic.com/rejuran" not in fetched                 # 병원 사이트는 출처로 받지 않는다
    assert [f["id"] for f in item["research"]["facts"]] == ["F1"]                    # 인용이 페이지에 없는 사실은 버린다
    assert "[Reddit 1번 조사]" in sent[1] and "http" not in sent[1] and "Prime 통증 비교" in sent[1]   # 출처 나열 없이
    assert "초안에 이렇게 반영합니다" in sent[1] and "리쥬란: 주사 뒤 붓기" in sent[1]                    # 무엇을 반영하는지 한국어로
    assert item["status"] == "ready" and "https://pubmed.ncbi.nlm.nih.gov/123/" in item["sources"]
    assert "skinboundkorea.com" not in item["paste"]                                 # 조사 출처는 관련 글 링크가 아니다
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("레딧 1 조사")["args"] == ["pipeline.reddit", "research", "1"]
    assert router.parse("레딧 1 조사: 스킨부스터, 컨시어지")["args"] == ["pipeline.reddit", "research", "1", "--", "스킨부스터, 컨시어지"]
    prompts = []
    real = rd.llm.generate_json
    monkeypatch.setattr(rd.llm, "generate_json", lambda stage, text: (prompts.append((stage, text)), real(stage, text))[1])
    stages.clear()
    rd.research_and_draft(1, "스킨부스터, 컨시어지")                                    # 주제를 더 찾고 초안까지 다시
    assert "reddit_answer" in stages and "- 스킨부스터" in prompts[0][1] and "- 컨시어지" in prompts[0][1]


def test_reddit_pasted_text_without_subreddit_uses_home_and_set_sub_continues(env, monkeypatch):
    rd = _reddit_env(monkeypatch, focus=["KoreaSeoulBeauty", "KoreaPlasticSurgery"])
    rd.allow("KoreaSeoulBeauty", False)
    _answers, stages = _reddit_answers(rd, monkeypatch)
    sent = []
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda m, target=None: sent.append(m) or True)
    rd.want_text("Ultherapy vs Ultherapy Prime, anyone done both? I had it once four years ago and want it redone. " * 3)
    item = rd.load()["items"][0]
    assert item["sub"] == "KoreaSeoulBeauty" and "본거지 글로 봄" in sent[0]   # r/이름이 없으면 본거지
    assert stages == ["reddit_brief", "reddit_research", "reddit_answer", "reddit_review"] and item["status"] == "ready"
    state = rd.load()                                                                # 예전에 r/unknown 으로 기록된 같은 글을 다시 보내면 본거지로
    state["items"][0].update(sub="unknown", status="briefed")
    rd.save(state)
    rd.want_text("Ultherapy vs Ultherapy Prime, anyone done both? I had it once four years ago and want it redone. " * 3)
    assert rd.load()["items"][0]["sub"] == "KoreaSeoulBeauty"
    state = rd.load()                                                                # 정리만 받은 글에 커뮤니티를 알려 주면 바로 조사 → 초안
    state["items"].append({**item, "n": 2, "thread": "x2", "sub": "unknown", "status": "briefed"})
    rd.save(state)
    stages.clear()
    rd.set_sub(2, "KoreaSeoulBeauty")
    assert stages == ["reddit_research", "reddit_answer", "reddit_review"] and rd._item(rd.load(), 2)["status"] == "ready"


def test_mentions_ledger(env):
    mentions = importlib.import_module("pipeline.mentions")
    item = mentions.add("디렉터리", "Seoul travel blog list", "https://example.com/list", paid=True)
    assert item["kind"] == "directory" and "sponsored" in mentions.list_message()
    for name in ("Wikipedia", "Best clinic Seoul list"):
        with pytest.raises(mentions.MentionError):
            mentions.add("기타", name)
    with pytest.raises(mentions.MentionError):
        mentions.add("뉴스", "x")
    mentions.set_status(1, "신청")
    with pytest.raises(mentions.MentionError):
        mentions.set_status(1, "게재")                                       # 게재는 주소와 함께
    state = mentions.load()
    state["items"][0]["history"][-1]["at"] = "2026-09-01T10:00:00+09:00"
    mentions.save(state)
    assert "답 없음" in "\n".join(mentions.report_lines())
    mentions.set_status(1, "게재", "https://example.com/list#skinbound")
    assert "게재 1 (이번 주 새로 1)" in mentions.report_lines()[0]
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("언급 추가 기고 Korea Travel Mag https://mag.example/write 유료")["args"] == [
        "pipeline.mentions", "add", "기고", "Korea Travel Mag", "--url", "https://mag.example/write", "--paid"]
    assert router.parse("언급 1 거절 답장 옴")["args"] == ["pipeline.mentions", "set", "1", "거절", "--note", "답장 옴"]
    assert router._read_only("언급 목록")


def test_dataset_refresh_keeps_previous_baseline(env, monkeypatch):
    ds = importlib.import_module("pipeline.dataset")
    common = importlib.import_module("pipeline.common")
    monkeypatch.setattr(ds, "near_attractions", lambda: [])
    monkeypatch.setattr(ds, "fill_regions", lambda: [])
    old = {"as_of": "2026-11-02", "regions": [], "totals": {"total": 1}}
    common.save_json(ds.data_file(), old)
    raw = [{"sidoCdNm": "서울", "sgguCdNm": "강남구", "clCdNm": "의원", "yadmNm": "일반의원"}]
    ds.refresh(lambda params: {"totalCount": 1, "items": {"item": raw}})
    assert common.load_json(ds.history_dir() / "2026-11-02.json") == old
    assert ds.load()["totals"]["total"] == 1 and ds.load()["regions"]


def test_dataset_aggregates_without_institution_details(env, monkeypatch):
    ds = importlib.import_module("pipeline.dataset")
    site = importlib.import_module("pipeline.site")
    secret = {"yadmNm": "비밀피부과의원", "addr": "SECRET-ADDR", "telno": "02-SECRET", "hospUrl": "https://secret.example", "XPos": "1", "YPos": "2"}
    raw = [{**secret, "sidoCdNm": "서울", "sgguCdNm": "강남구", "clCdNm": "의원"},
           {**secret, "yadmNm": "일반의원", "sidoCdNm": "서울", "sgguCdNm": "강남구", "clCdNm": "의원"},
           {**secret, "yadmNm": "대학병원", "sidoCdNm": "부산", "sgguCdNm": "해운대구", "clCdNm": "상급종합"}]
    calls = []

    def get(params):
        calls.append(params)
        return {"totalCount": 3, "items": {"item": raw}}
    monkeypatch.setattr(ds, "near_attractions", lambda: [{"name": "Coex", "radius_m": 700, "institutions": 5, "as_of": "2026-10-01"}])
    monkeypatch.setattr(ds, "regions_en", lambda: {"서울": "Seoul", "강남구": "Gangnam-gu", "부산": "Busan", "해운대구": "Haeundae-gu"})
    data = ds.refresh(get)
    assert calls[0]["dgsbjtCd"] == "14" and data["totals"] == {"total": 3, "clinics": 2, "hospitals": 1, "named_dermatology": 1}
    assert data["regions"][0]["sggu"] == "강남구" and data["regions"][0]["total"] == 2
    cfg = {**site.config(), "data_page": True}
    published = "\n".join([ds.data_file().read_text(encoding="utf-8"), ds.to_csv(data), site.render_data(cfg, data)])
    for word in ("비밀", "SECRET", "secret.example", "일반의원", "대학병원"):
        assert word not in published                                          # 공개물에 기관 정보 없음
    assert "not counts of dermatologists" in published and '"@type": "Dataset"' in published
    assert site.data_ready({"data_page": False}) is None                      # 켜기 전에는 공개하지 않는다
    assert "/data/" not in site.render_sitemap({**site.config(), "data_page": False}, [])
    with pytest.raises(ds.DatasetError):
        ds.fetch_rows(lambda p: {"totalCount": 3, "items": {"item": raw[:1]}})  # 덜 읽으면 실패


def test_index_effect_compares_slopes_with_control_group(env):
    sc = importlib.import_module("pipeline.search_console")
    assert sc.slope([1, 2, 3]) == 1 and sc.slope([5]) == 0
    requested = next(iter(sc.INDEX_REQUESTED))
    control = next(iter(sc.INDEX_CONTROL))

    class Resp:
        status_code = 200

        def json(self):
            rows = []
            for week, (req, ctl) in enumerate([(0, 1), (1, 1), (2, 1), (5, 1), (15, 2), (30, 3)]):
                day = (date(2026, 10, 12) + timedelta(days=7 * week)).isoformat()
                rows += [{"keys": [day, f"https://x/{requested}/"], "impressions": req}, {"keys": [day, f"https://x/{control}/"], "impressions": ctl},
                         {"keys": [day, "https://x/new-post/"], "impressions": 99}]
            return {"rows": rows}

    class Session:
        def post(self, url, json, timeout):
            return Resp()
    early = sc.index_effect(date(2026, 11, 12), Session())
    assert early["done"] == 1 and "판정 전" in sc.effect_verdict(early)
    data = sc.index_effect(date(2026, 11, 30), Session())
    assert data["weeks"]["requested"] == [0, 1, 2, 5, 15, 30] and data["requested"]["before"] == 1 and data["requested"]["after"] == 12.5
    assert "효과 가능성" in sc.effect_verdict(data)
    assert "판정 불가" in sc.effect_verdict({**data, "weeks": {"requested": [0, 0, 0, 1, 2, 3], "control": [0] * 6}})
    assert "비교군도" in sc.effect_verdict({**data, "control": {"before": 0, "after": 20}})
    assert "변화 없음" in sc.effect_verdict({**data, "requested": {"before": 3, "after": 1}})


def test_bing_submit_and_index_line_hide_the_key(env, monkeypatch):
    sc = importlib.import_module("pipeline.search_console")
    sent = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"d": [{"InIndex": 1, "InLinks": 0}, {"InIndex": 11, "InLinks": 2}]}'

    def urlopen(req, timeout=0):
        sent.append(req)
        return Resp()
    monkeypatch.setattr(sc.urllib.request, "urlopen", urlopen)
    assert sc.bing_submit([f"https://x/{i}/" for i in range(150)], "KEY") == 100
    assert len(json.loads(sent[0].data)["urlList"]) == 100 and "SubmitUrlBatch" in sent[0].full_url
    assert sc.bing_index("KEY") == {"in_index": 11, "in_links": 2}

    def fail(req, timeout=0):
        raise urllib.error.URLError("https://x?apikey=KEY")
    monkeypatch.setattr(sc.urllib.request, "urlopen", fail)
    with pytest.raises(sc.SearchError) as e:
        sc.bing_submit(["https://x/"], "KEY")
    assert "KEY" not in str(e.value)


def test_search_console_reports_changes_and_missing_setup(env, monkeypatch):
    sc = importlib.import_module("pipeline.search_console")
    monkeypatch.delenv("GSC_SERVICE_ACCOUNT_FILE", raising=False)
    monkeypatch.delenv("BING_WEBMASTER_KEY", raising=False)
    assert sc.report_lines() == ["🔍 구글 검색: 연결 안 됨", "🔍 Bing 검색: 연결 안 됨"]

    class Resp:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    class Session:
        def post(self, url, json, timeout):
            if "urlInspection" in url:
                return Resp({"inspectionResult": {"indexStatusResult": {"coverageState": "Submitted and indexed"}}})
            key = json["dimensions"][0]
            recent = json["startDate"] == "2026-10-24"
            return Resp({"rows": [{"keys": ["https://x/a/" if key == "page" else "rejuran"], "clicks": 2 if recent else 1, "impressions": 30 if recent else 10, "position": 12.5}]})
    data = sc.gsc_stats(7, date(2026, 11, 2), Session())
    assert data["totals"] == {"clicks": 2, "impressions": 30} and data["previous"]["impressions"] == 10
    assert sc.index_status(["https://x/a/"], Session())["Submitted and indexed"] == 1
    monkeypatch.setenv("GSC_SERVICE_ACCOUNT_FILE", "x.json")
    monkeypatch.setattr(sc, "_session", Session)
    monkeypatch.setattr(sc, "index_status", lambda urls, session=None: Counter({"Submitted and indexed": 1}))
    monkeypatch.setattr(sc, "effect_lines", lambda today=None, session=None: [])
    text = "\n".join(sc.report_lines(7, date(2026, 11, 2)))
    assert "노출 10 → 30" in text and "rejuran (30)" in text and "12.5위" in text and "색인: Submitted and indexed 1" in text


def _note_data():
    return {"as_of": "2026-11-02", "totals": {"total": 1000, "clinics": 900, "hospitals": 100, "named_dermatology": 100},
            "regions": [{"sido": "서울", "sggu": "강남구", "total": 500, "clinics": 490, "hospitals": 10, "named_dermatology": 80},
                        {"sido": "부산", "sggu": "해운대구", "total": 300, "clinics": 290, "hospitals": 10, "named_dermatology": 10},
                        {"sido": "경기", "sggu": "분당구", "total": 200, "clinics": 120, "hospitals": 80, "named_dermatology": 10}], "attractions": []}


def test_data_note_checks_numbers_and_publishes_only_after_approval(env, monkeypatch):
    dn = importlib.import_module("pipeline.data_notes")
    ds = importlib.import_module("pipeline.dataset")
    site = importlib.import_module("pipeline.site")
    monkeypatch.setattr(ds, "load", _note_data)
    monkeypatch.setattr(ds, "regions_en", lambda: {"서울": "Seoul", "강남구": "Gangnam-gu", "부산": "Busan", "해운대구": "Haeundae-gu", "경기": "Gyeonggi", "분당구": "Bundang-gu"})
    assert "50.0%" in dn.build_where(_note_data())["numbers"] and "Gangnam-gu, Seoul: 500" in dn.build_where(_note_data())["numbers"]
    good = {"title": "Half of institutions are in Seoul", "description": "As of 2026-11-02.", "markdown": "As of 2026-11-02, Seoul has 500 institutions, 50.0% of 1,000.\n\n<script>x</script>## Why?\nThe data cannot say."}
    answers = {"data_note_write": good, "data_note_review": {"ok": True, "issues": [], "ko": "번역"}}
    monkeypatch.setattr(dn.llm, "generate_json", lambda stage, text: (answers[stage], None))
    note = dn.draft("where")
    assert note["status"] == "review" and "데이터글 승인" in dn.review_message(note) and dn.published() == []
    cfg = {**site.config(), "data_page": True}
    assert "/data/notes/where/" not in site.render_sitemap(cfg, [])            # 승인 전에는 공개 안 됨
    assert dn.main(["approve"]) == 0                                           # 검수 대기 글이 하나면 id 없이
    assert [n["id"] for n in dn.published()] == ["where"]
    html = site.render_note(cfg, dn.published()[0])
    assert "not a count of dermatologists" in html and "<script" not in html.split("</head>")[1].split("<footer")[0] and "/data/notes/where/" in site.render_sitemap(cfg, [])

    answers["data_note_write"] = {**good, "markdown": "Seoul has 777 institutions."}   # 목록에 없는 숫자
    note = dn.draft("where")
    assert note["status"] == "blocked" and any("777" in p for p in note["problems"]) and "⛔" in dn.review_message(note)
    assert dn.main(["approve", "where"]) == 2 and dn.published() == []         # 걸린 글은 승인 불가
    answers["data_note_write"] = good
    answers["data_note_review"] = {"ok": False, "issues": [{"problem": "과한 해석"}], "ko": ""}
    assert dn.draft("where")["problems"] == ["과한 해석"]
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse("데이터글 승인 where")["args"] == ["pipeline.data_notes", "approve", "where"]
    assert router.parse("데이터글 승인")["args"] == router.parse("Where 승인")["args"] == ["pipeline.data_notes", "approve"]


def test_changes_note_compares_snapshots_by_hand_checked_numbers(env, monkeypatch):
    dn = importlib.import_module("pipeline.data_notes")
    ds = importlib.import_module("pipeline.dataset")
    row = lambda sido, sggu, total: {"sido": sido, "sggu": sggu, "total": total}
    old = {"as_of": "2026-11-02", "totals": {"total": 340}, "regions": [row("서울", "강남구", 200), row("부산", "해운대구", 100), row("경기", "분당구", 30), row("서울", "옛구", 10)]}
    new = {"as_of": "2027-01-01", "totals": {"total": 347}, "regions": [row("서울", "강남구", 210), row("부산", "해운대구", 95), row("경기", "분당구", 30), row("서울", "새구", 12)]}
    monkeypatch.setattr(ds, "regions_en", lambda: {"서울": "Seoul", "부산": "Busan", "경기": "Gyeonggi", "강남구": "Gangnam-gu", "해운대구": "Haeundae-gu", "분당구": "Bundang-gu", "옛구": "Old-gu", "새구": "New-gu"})
    spec = dn.build_changes(new, old)
    text = spec["numbers"]
    assert "nationwide: increased by 7, from 340 to 347 (+2.1%)" in text
    assert "Seoul: increased by 12, from 210 to 222 (+5.7%)" in text and "Busan: decreased by 5, from 100 to 95 (-5.0%)" in text
    assert "Gangnam-gu, Seoul: increased by 10, from 200 to 210 (+5.0%)" in text and "Haeundae-gu, Busan: decreased by 5, from 100 to 95 (-5.0%)" in text
    assert "Districts compared: 3" in text and "Districts that increased: 1" in text and "Districts that decreased: 1" in text and "Districts unchanged: 1" in text
    assert "only one date, not compared: 2" in text and "Old-gu" not in text and "New-gu" not in text     # 이름 변경을 증감으로 치지 않는다
    assert spec["table"][1] == ["Gangnam-gu, Seoul", "200", "210", "+10", "+5.0%"] and spec["table"][2][3] == "-5"

    monkeypatch.setattr(ds, "load", lambda: new)
    with pytest.raises(dn.NoteError, match="이전 데이터"):
        dn.draft("changes")                                                    # 기준이 없으면 만들지 않는다
    common.save_json(ds.history_dir() / "2026-11-02.json", old)
    common.save_json(ds.history_dir() / "2027-01-01.json", new)                # 같은 날 다시 갱신해도
    assert ds.previous_snapshot("2027-01-01")["as_of"] == "2026-11-02"         # 자기 자신과 비교하지 않는다
    good = {"title": "A small net rise", "description": "From 2026-11-02 to 2027-01-01.", "markdown": "From 340 to 347 between 2026-11-02 and 2027-01-01, per HIRA."}
    answers = {"data_note_write": good, "data_note_review": {"ok": True, "issues": [], "ko": "번역"}}
    monkeypatch.setattr(dn.llm, "generate_json", lambda stage, text: (answers[stage], None))
    note = dn.draft("changes")
    assert note["id"] == "changes-2027-01-01" and note["status"] == "review" and note["compare_to"] == "2026-11-02" and "2026-11-02 대비" in dn.review_message(note)
    answers["data_note_write"] = {**good, "markdown": "It rose by 8."}         # 틀린 증감 숫자는 차단
    assert dn.draft("changes")["status"] == "blocked"
    assert dn.number_problems("Over a two-month period.", "") and not dn.number_problems("It compares two dates.", "")
    tie = lambda *values: [{"value": v} for v in values]
    assert dn._leaders(tie(9, 5, 4, 4), 3) == (tie(9, 5, 4, 4), None)           # 동률이 조금이면 함께
    assert dn._leaders(tie(9, 5, 1, 1, 1, 1, 1, 1), 3) == (tie(9, 5), {"count": 6, "value": 1})   # 많으면 이름 없이 개수만
    many = [row("서울", f"구{i}", 5) for i in range(10)]
    grown = [row("서울", f"구{i}", 6) for i in range(10)]
    monkeypatch.setattr(ds, "regions_en", lambda: {"서울": "Seoul", **{f"구{i}": f"Gu{i}" for i in range(10)}})
    spec = dn.build_changes({"as_of": "2027-01-01", "totals": {"total": 60}, "regions": grown}, {"as_of": "2026-11-02", "totals": {"total": 50}, "regions": many})
    assert "Tied at the next level: 10, each increased by 1. The source names them" in spec["numbers"] and spec["table"] == [["Province", "2026-11-02", "2027-01-01", "Change", "Change %"], ["Seoul", "50", "60", "+10", "+20.0%"]]
    monkeypatch.setattr(ds, "regions_en", lambda: {"서울": "Seoul", "부산": "Busan", "경기": "Gyeonggi", "강남구": "Gangnam-gu", "해운대구": "Haeundae-gu", "분당구": "Bundang-gu", "옛구": "Old-gu", "새구": "New-gu"})
    missing = {**new,"regions": new["regions"] + [row("서울", "모르는구", 1)]}
    assert "only one date, not compared: 3" in dn.build_changes(missing, old)["numbers"]
    with pytest.raises(dn.NoteError, match="영문 지역명"):
        dn.build_changes({**missing, "regions": missing["regions"] + [row("서울", "모르는구2", 1)]}, {**old, "regions": old["regions"] + [row("서울", "모르는구2", 3)]})


def test_share_experiment_alternates_and_compares_threads_stats(env, monkeypatch):
    social = importlib.import_module("pipeline.social")
    path = _published("2026-W41-10-rejuran-x", live=True)
    draft = common.load_json(path / "draft.json")
    facts = draft["facts"]
    good = {"style": "surprise", "x": "Booking a laser before your flight? Check timing with your doctor.", "threads": "Booking a laser before your flight? Check timing with your doctor.", "fact_ids": [facts[0]["id"]]}
    common.save_json(path / "social.json", {"version": 2, "draft_id": draft["id"], "title": "T", "blog_url": "https://x/a/", "created_at": "2026-10-01", "items": {}})
    monkeypatch.setattr(social, "experiment", lambda: {"start": "2026-11-03", "end": "2026-11-30"})
    monkeypatch.setattr(social, "now_kst", lambda: datetime(2026, 11, 3, 10, tzinfo=social.KST))
    monkeypatch.setattr(social, "live_slugs", lambda: {draft["id"]: "a"})
    monkeypatch.setattr(social.llm, "generate_json", lambda stage, text: (good, None))
    assert social.compose_shares() == ([path.name], [])
    item = social.load_social(path)["items"]["share"]
    assert item["status"] == "ready" and social.sealed(item) and social.share_pending() == []
    good2 = {**good, "x": "It is guaranteed safe.", "threads": "It is guaranteed safe."}
    monkeypatch.setattr(social.llm, "generate_json", lambda stage, text: (good2, None))
    assert social.compose_share(path)["status"] == "blocked"                  # 규칙 검사는 같다
    monkeypatch.setattr(social.llm, "generate_json", lambda stage, text: (good, None))
    social.compose_share(path)
    assert social.experiment_active(date(2026, 11, 30)) and not social.experiment_active(date(2026, 12, 1))

    data = social.load_social(path)
    data["items"]["share"]["channels"]["threads"]["posted"] = {"url": "https://threads.com/p/1/", "at": "2026-11-04T00:00:00+00:00"}
    data["items"]["fact"] = {"status": "ready", "channels": {"threads": {"text": "x", "posted": {"url": "https://threads.com/p/2", "at": "2026-11-05T00:00:00+00:00"}}}, "scheduled_on": "2026-11-05"}
    data["items"]["old"] = {"status": "ready", "channels": {"threads": {"text": "x", "posted": {"url": "https://threads.com/p/3", "at": "2026-10-05T00:00:00+00:00"}}}, "scheduled_on": "2026-10-05"}
    common.save_json(path / "social.json", data)
    stats = {"https://threads.com/p/1": {"views": 40, "likes": 2, "shares": 1}, "https://threads.com/p/3": {"views": 999}}
    result = social.experiment_results(stats)
    assert result["share"]["posts"] == 1 and result["share"]["views"] == 40 and result["other"]["posts"] == 0 and result["unread"] == 1
    lines = "\n".join(social.experiment_lines(stats))
    assert "글당 조회 40.0" in lines and "공유 1.0" in lines and "못 읽은 게시물 1개" in lines


def test_trust_check_every_four_weeks(env, monkeypatch):
    report = importlib.import_module("pipeline.07_report")
    monkeypatch.setattr(common, "load_yaml", lambda n, _o=common.load_yaml:
                        {"review": {"trust_start": "2026-10-05", "check_weeks": 4}} if n == "channels.yaml" else _o(n))
    path = common.log_dir() / "review_agreement.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("date,draft_id,auto_grade,human_decision,agree\n"
                    "2026-10-06,a,caution,approve,0\n2026-10-10,b,pass,approve,1\n2026-10-15,c,pass,revise,0\n", encoding="utf-8")
    assert report.trust_check(date(2026, 10, 25)) == []                              # 4주 전
    lines = report.trust_check(date(2026, 11, 1))                                    # 4주가 찬 일요일
    assert "4주차, 10/05~11/01" in lines[0] and "1단계" in lines[0]
    assert "✅ 인데 사람이 고치거나 폐기: 1건" in "\n".join(lines) and "단계 유지" in lines[-1]
    assert report.trust_check(date(2026, 11, 8)) == []                               # 다음 점검은 8주차
    assert "8주차" in report.trust_check(date(2026, 11, 29))[0]


def test_social_reaction_lines_from_insights(env, monkeypatch):
    env.responses["social"] = SOCIAL
    social_mod.compose(_published())
    social_mod.record(social_mod.resolve("1"), "threads", "https://www.threads.com/@skinboundkorea/post/abc")
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "t")

    def fake_http(method, url, params=None, headers=None, body=None):
        if url.endswith("/me"):
            return {"id": "42"}
        if url.endswith("/42/threads_insights"):
            return {"data": [{"name": "views", "values": [{"value": 30}, {"value": 12}]},
                             {"name": "likes", "values": [{"value": 2}]},
                             {"name": "followers_count", "total_value": {"value": 5}}]}
        return {"access_token": "t"}
    monkeypatch.setattr(social_mod, "_http", fake_http)
    lines = social_mod.reaction_lines(7)
    assert lines[0].startswith("💬 SNS 게시 (지난 7일): Threads 1 · X 0")
    assert "조회 42 · 좋아요 2" in lines[1] and "팔로워 5" in lines[1]
    monkeypatch.setattr(social_mod, "_http", lambda *a, **k: (_ for _ in ()).throw(
        social_mod.SocialError('GET x → 403: {"error":{"code":10,"message":"Application does not have permission"}}')))
    assert "인사이트 권한 필요" in social_mod.reaction_lines(7)[1]


def test_site_markdown_versions_and_ai_robots(site_env, monkeypatch):
    path = _published("2026-W40-01-what-is-rejuran", live=False)
    draft = common.load_json(path / "draft.json")
    draft["blog"]["markdown"] = "Downtime is 1-3 days [F1].\n\n<script>x</script>"
    common.save_json(path / "draft.json", draft)
    site_mod.build()
    dist = site_mod.dist_dir()
    md = (dist / "what-is-rejuran" / "index.md").read_text(encoding="utf-8")
    assert md.startswith("# What is Rejuran?") and f"[1]({URL})" in md and "<script>" not in md and "## Sources" in md
    assert "Downtime is 1-3 days" in (dist / "llms-full.txt").read_text(encoding="utf-8")
    assert "/what-is-rejuran/index.md" in (dist / "llms.txt").read_text(encoding="utf-8")
    robots = (dist / "robots.txt").read_text(encoding="utf-8")
    assert "User-agent: OAI-SearchBot\nAllow: /" in robots and "User-agent: Bytespider\nAllow: /" in robots
    assert "Disallow" not in robots                                         # 막는 크롤러 없음 (2026-11-20)


def _link_post(slug, title, md="", kind="procedure", date="2026-11-01", keywords=(), **draft):
    return {"slug": slug, "date": date, "draft": {"content_type": kind, "topic": {"keywords": list(keywords)},
                                               "blog": {"title": title, "markdown": md}, **draft}}


def test_aftercare_product_link_matches_needs_not_forced(monkeypatch):
    site_links = importlib.import_module("pipeline.site_links")
    # 시술·여행 글 끝에 관리 권고가 맞는 화장품 글 1편 (2026-11-20) — 관련도 먼저, 제휴 링크는 동점일 때만
    laser = _link_post("laser", "Laser toning in Korea", "Use sunscreen daily. SPF 50 and UV care matter. Moisturize.")
    sun = _link_post("sun", "How to choose a sunscreen at Olive Young", kind="skincare", date="2026-10-01")
    cream = _link_post("cream", "Olive Young moisturizer picks", kind="skincare", date="2026-11-15")
    labels = _link_post("labels", "How to read Korean cosmetic labels", kind="skincare", date="2026-11-18")
    ad = _link_post("ad", "Sunscreen sponsored", kind="skincare", sponsor={"id": "x"})
    posts = [laser, sun, cream, labels, ad]
    rel = site_links.related(laser, posts)
    assert [q["slug"] for q in rel["products"]] == ["sun"]               # 자외선 3번 > 보습 1번, 최신보다 관련도
    assert sun not in rel["more"]                                         # 같은 글 두 번 안 건다
    plain = _link_post("plain", "Botox basics", "Ask your doctor.")
    assert site_links.related(plain, posts + [plain])["products"] == []    # 맞는 게 없으면 안 붙인다
    assert site_links.related(sun, posts)["products"] == []                # 화장품 글 자신에는 없음
    sponsored = _link_post("sp", "Laser at a clinic", "sunscreen", sponsor={"id": "x"})
    assert site_links.related(sponsored, posts + [sponsored])["products"] == []  # 스폰서 글에는 없음
    # 동점이면 제휴 링크 있는 글 먼저 (날짜보다)
    monkeypatch.setattr(site_links, "has_affiliate", lambda q: q["slug"] == "sun2")
    sun2 = _link_post("sun2", "Gentle sunscreen picks", kind="skincare", date="2026-09-01")
    assert site_links.related(laser, posts + [sun2])["products"][0]["slug"] == "sun2"
    monkeypatch.setattr("pipeline.site.category_label", lambda d: "Guide")
    out = site_links.related_html(laser, posts + [sun2])
    assert "Choosing everyday aftercare products" in out and "· affiliate links" in out
    assert "recover" not in out.lower() and "heal" not in out.lower()   # 회복 효과를 암시하지 않는다


def test_citation_check_counts_our_domain(env, monkeypatch, tmp_path):
    cc = importlib.import_module("pipeline.citation_check")
    monkeypatch.setattr(cc, "ENGINES", cc.ENGINES[:1])                  # 기준 엔진(Gemini)만 — 세 엔진은 아래 테스트
    monkeypatch.setattr(cc, "questions", lambda: ["q1", "q2"])
    monkeypatch.setattr(cc, "domain", lambda: "skinboundkorea.com")
    answers = {"q1": llm.LLMResult(text="...", model="m", stage="citation_check", grounding_urls=[
                   {"url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/x", "title": "skinboundkorea.com"}]),
               "q2": llm.LLMResult(text="...", model="m", stage="citation_check", grounding_urls=[
                   {"url": "https://www.aad.org/x", "title": "AAD"}]),
               "q3": llm.LLMResult(text="...", model="m", stage="citation_check", grounding_urls=[])}
    monkeypatch.setattr(cc, "questions", lambda: ["q1", "q2", "q3"])
    calls = Counter()

    def generate(stage, text):
        q = text.rsplit(" ", 1)[-1]
        calls[q] += 1
        return answers[q]
    monkeypatch.setattr(cc.llm, "generate", generate)
    web.set_resolver(lambda url: "https://skinboundkorea.com/rejuran-guide/")   # 검색 연동 리디렉션 → 실제 주소
    try:
        res = cc.check()
    finally:
        web.set_resolver()
    assert (res["cited"], res["measured"], res["total"]) == (1, 2, 3) and res["results"][1]["sources"] == ["aad.org"]
    assert res["results"][0]["urls"] == ["https://skinboundkorea.com/rejuran-guide/"]   # 인용된 페이지 주소도 남긴다
    assert res["results"][1]["urls"] == ["https://www.aad.org/x"] and res["results"][2]["urls"] == []
    assert calls == {"q1": 1, "q2": 1, "q3": 2}                     # 출처 없을 때만 한 번 더
    web.set_resolver(lambda url: None)                                                    # 못 풀면 주소는 빼고 도메인만
    try:
        assert cc.check()["results"][0]["urls"] == []
    finally:
        web.set_resolver()
    line = cc.report_lines(res)[0]
    assert "우리 사이트 인용 1/2" in line and "측정 실패 1" in line
    # 이름·우리만 답할 질문은 따로 센다 — 맨 위 숫자(추이 비교)는 일반 질문만 (2026-11-20)
    answers["b"] = llm.LLMResult(text="Skinboundkorea.com is a guide", model="m", stage="citation_check", grounding_urls=[])
    answers["o"] = llm.LLMResult(text="...", model="m", stage="citation_check",
                                 grounding_urls=[{"url": "https://hira.or.kr/x", "title": "HIRA"}])
    monkeypatch.setattr(cc, "questions", lambda: [("general", "q2"), ("brand", "b"), ("original", "o")])
    res = cc.check()
    assert (res["cited"], res["measured"], res["total"]) == (0, 1, 1)
    assert res["groups"]["brand"] == {"total": 1, "measured": 1, "cited": 1} and res["groups"]["original"]["cited"] == 0
    assert "이름 질문 1/1 · 우리만 답할 질문 0/1" in "\n".join(cc.report_lines(res))
    cfg = common.load_yaml("citation_prompts.yaml")                        # 실제 설정에 세 묶음이 다 있다
    assert len(cfg["questions"]) == 20 and cfg["brand"] and cfg["original"]



def test_citation_check_compares_engines_and_skips_broken_one(env, monkeypatch):
    cc = importlib.import_module("pipeline.citation_check")
    monkeypatch.setattr(cc, "domain", lambda: "skinboundkorea.com")
    monkeypatch.setattr(cc, "questions", lambda: [("general", "q1"), ("general", "q2"), ("brand", "b")])
    text = "Answer.\nhttps://www.skinboundkorea.com/rejuran/ and https://aad.org/x."

    def generate(stage, prompt):
        if stage == "citation_check_claude":
            raise llm.LLMError("claude 로그인 만료")
        if stage == "citation_check_chatgpt":
            assert "list every source URL" in prompt                       # CLI 엔진은 본문에 주소를 적게
            return llm.LLMResult(text=text, model="codex", stage=stage, grounding_urls=llm.text_urls(text))
        return llm.LLMResult(text="...", model="m", stage=stage, grounding_urls=[{"url": "https://aad.org/y", "title": ""}])
    monkeypatch.setattr(cc.llm, "generate", generate)
    res = cc.check()
    assert (res["cited"], res["measured"], res["total"]) == (0, 2, 2)      # 맨 위 숫자는 Gemini 그대로
    assert res["engines"]["ChatGPT"]["cited"] == 2 and res["engines"]["ChatGPT"]["groups"]["brand"]["cited"] == 1
    assert "Claude" in res["skipped"] and not [r for r in res["results"] if r["engine"] == "Claude"]
    out = "\n".join(cc.report_lines(res))
    assert "ChatGPT 검색: 인용 2/2 · 이름 질문 1/1" in out and "Claude: 측정 못함" in out
    assert [u["url"] for u in llm.text_urls(text)] == ["https://www.skinboundkorea.com/rejuran/", "https://aad.org/x"]

def test_experiment_flow_prompts_then_clips_then_score(env, monkeypatch, tmp_path):
    exp = importlib.import_module("pipeline.experiment")
    render = importlib.import_module("pipeline.04_render_video")
    path = _published("2026-W41-10-rejuran-x", live=False)
    draft = common.load_json(path / "draft.json")
    draft["shortform"]["lines"] = [{"voice": "Line one."}, {"voice": "Line two."}]
    common.save_json(path / "draft.json", draft)
    monkeypatch.setattr(exp, "config", lambda: {"send_hour": 10, "scenes": 2, "style": "Soft light.",
                                                "schedule": [{"date": "2026-10-23", "method": "B", "post": "W41-10"}]})
    env.responses["scene_prompts"] = {"scenes": [{"lines": [1], "prompt": "Sunlight on a towel."},
                                                 {"lines": [2], "prompt": "A calendar on a desk."}]}
    monkeypatch.setattr(render, "voice_lines", lambda d, cache: [(cache / "1.mp3", 2.0), (cache / "2.mp3", 3.0)])  # 음성 길이로 장면 2개
    day = datetime(2026, 10, 23, 10, 5, tzinfo=exp.KST)
    assert exp.daily_message(day.replace(hour=9)) == ""                               # 10시 전
    msg = exp.daily_message(day)
    assert "[오늘의 실험 2026-10-23-B-W41-10]" in msg and "1. Sunlight on a towel. Soft light." in msg
    assert exp.daily_message(day.replace(hour=15)) == ""                              # 하루 한 번
    assert exp.poll_message() == ""                                                   # 영상이 아직 없음
    built = []
    monkeypatch.setattr(render, "make_video", lambda d, out, fn, fade=0.0, captions=True: built.append((out, fade)) or {"seconds": 40.0})
    clips = exp.root() / "2026-10-23-B-W41-10" / "clips"
    for n in (1, 2):
        (clips / f"{n}.mp4").write_bytes(b"x")
    out = exp.poll_message()
    assert "[실험 완성 2026-10-23-B-W41-10]" in out and "MEDIA:" in out and built
    assert "✅ 2026-10-23-B-W41-10 점수 기록" in exp.score("최근", 4, 3, 5, "예")
    assert "B 12.0" in exp.summary()


def test_experiment_orders_flow_files_and_cuts_shots_per_line(monkeypatch, tmp_path):
    exp = importlib.import_module("pipeline.experiment")
    render = importlib.import_module("pipeline.04_render_video")
    scenes = [{"lines": [1, 2], "prompt": "Close-up of a bare hand resting on a textured surface."},
              {"lines": [3], "prompt": "Overhead shot of a plain calendar on a wooden desk."}]
    files = [tmp_path / "Calendar_on_wooden_desk_2026.mp4", tmp_path / "Hand_resting_on_textured_surface_2026.mp4"]
    assert exp.order_clips(files, scenes) == files[::-1]                       # Flow 이름 ↔ 프롬프트 단어로 짝
    numbered = [tmp_path / "2_b.mp4", tmp_path / "10_c.mp4", tmp_path / "1_a.mp4"]
    assert [c.name for c in exp.order_clips(numbered, [])] == ["1_a.mp4", "2_b.mp4", "10_c.mp4"]
    monkeypatch.setattr(render, "duration", lambda p: 8.0)
    # 음성 길이로 장면 계획: 7초 넘는 줄은 두 장면으로 (느리게 늘리지 않음)
    plan = exp.plan_scenes([3.0, 10.0])
    assert [(p["lines"], p["part"], p["parts"], p["seconds"]) for p in plan] == [([1], 1, 1, 3.0), ([2], 1, 2, 5.0), ([2], 2, 2, 5.0)]
    timeline = [{"start": 0.0}, {"start": 3.0}]
    clips = [tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "c.mp4"]
    segs, _ = exp.clip_segments(clips, plan)(None, timeline, 13.0, tmp_path)
    assert [(s[0].name, s[1], s[2], s[3]) for s in segs] == [("a.mp4", 3.0, 1.0, exp.HEAD_SEC), ("b.mp4", 5.0, 1.0, exp.HEAD_SEC),
                                                          ("c.mp4", 5.0, 1.0, exp.HEAD_SEC)]   # 1배속, 각 클립 앞부분부터
    assert all(s[3] + s[1] + exp.TRANSITION <= 8.0 for s in segs)              # 겹쳐 넘기기까지 8초 안에
    # 빠진 장면 → 남는 클립 → (없으면) 앞 장면 클립의 남은 부분
    segs, _ = exp.clip_segments([clips[0], None, None], plan, [tmp_path / "spare.mp4"])(None, timeline, 13.0, tmp_path)
    assert [(s[0].name, s[3]) for s in segs] == [("a.mp4", exp.HEAD_SEC), ("spare.mp4", exp.HEAD_SEC),
                                               ("spare.mp4", exp.HEAD_SEC)]   # 예비도 없고 앞 클립 남은 부분(2.7초)도 모자라면 최후로 처음부터 (경고 로그)


def test_compose_crossfades_between_cuts(tmp_path):
    render = importlib.import_module("pipeline.04_render_video")
    cmd = " ".join(render.compose_cmd([(tmp_path / "a.mp4", 3.0, 1.0, 0.3, 1.0), (tmp_path / "b.mp4", 5.0, 1.0, 0.3, 1.0),
                                       (tmp_path / "c.mp4", 5.0, 1.0, 0.3, 1.0)], None, 13.0, 0.4))
    assert "xfade=transition=fade:duration=0.400:offset=3.000" in cmd and "offset=8.000[bg]" in cmd
    assert "-t 3.400" in cmd and "-t 5.400" in cmd and "-t 5.000" in cmd       # 마지막 컷 말고는 겹칠 만큼 더


def test_experiment_sends_scene_prompts_one_by_one(env, monkeypatch):
    exp = importlib.import_module("pipeline.experiment")
    sent = []
    monkeypatch.setattr(importlib.import_module("pipeline.worker"), "hermes_send", lambda text: sent.append(text) or True)
    assert exp.send_prompts([{"n": 1, "prompt": "A."}, {"n": 2, "prompt": "B."}]) and sent == ["#1 / 2\nA.", "#2 / 2\nB."]


def test_social_openers_filtered_by_rules_then_picked_by_other_vendor(env):
    vendor = {"claude_cli": "anthropic", "gemini": "google"}
    assert vendor[llm.stage_config("social")["provider"]] != vendor[llm.stage_config("pick_opener")["provider"]]
    env.responses["social"] = {**SOCIAL, "link": {**SOCIAL_LINK, "openers": [
        "The best Rejuran trick.",                       # 금지 표현 → 후보에서 빠짐
        "Rejuran before a Seoul trip: how long do bumps last?",
        "Salmon DNA, explained plainly."]}}
    env.responses["pick_opener"] = {"link": {"pick": 2, "why": "specific"}}
    _published()
    assert social_mod.main(["compose"]) == 0
    item = common.load_json(common.content_dir("approved") / "2026-W40-01-what-is-rejuran" / "social.json")["items"]["link"]
    assert item["opener"]["candidates"][0].startswith("Rejuran before")   # 걸린 후보는 Gemini 에 안 보냄
    assert item["channels"]["threads"]["text"].startswith("Salmon DNA, explained plainly.")
    assert item["status"] == "ready"
    assert social_mod.with_opener("old\nrest", "new") == "new\nrest"


def test_explainer_screen_text_only_from_facts(env):
    ex = importlib.import_module("pipeline.explainer")
    draft = {"facts": [{"id": "F1", "text": "One trial used 3 sessions 2 weeks apart.", "url": "https://pubmed.ncbi.nlm.nih.gov/1/"}],
             "shortform": {"lines": [{"voice": "How many sessions?"}, {"voice": "Redness fades."}, {"voice": "Ask a doctor."}]}}
    beats, problems = ex.check(draft, [
        {"line": 1, "kind": "timeline", "count": 3, "interval": "2 weeks apart", "label": "One trial", "fact_ids": ["F1"]},
        {"line": 2, "kind": "big_number", "value": "90", "unit": "%", "label": "fade in a day"},      # 사실에 없는 수치
        {"line": 3, "kind": "icon_scene", "icon": "rocket", "label": "The best clinic"}])           # 금지 표현·없는 아이콘
    assert beats[0]["kind"] == "timeline" and not any(p.startswith("1번") for p in problems)
    assert beats[1] == {"line": 2, "kind": "icon_scene", "icon": "drop", "label": "", "note": ""} and any("90" in p for p in problems)
    assert beats[2]["label"] == "" and beats[2]["icon"] == "drop"
    assert ex.sources(draft, beats[0]) == "Source: pubmed.ncbi.nlm.nih.gov"
    p = ex.props(draft, beats, [{"start": 0.0, "end": 2.2, "voice": "a"}, {"start": 2.5, "end": 4.7, "voice": "b"},
                                {"start": 5.0, "end": 6.8, "voice": "c"}], 7.0, [])
    assert p["lines"][1] == {"start": 2.5, "end": 4.7, "voice": "b"} and p["disclosure"] == "AI-generated content"
    assert [(b["start"], b["end"]) for b in p["beats"]] == [(0.0, 2.5), (2.5, 5.0), (5.0, 7.0)]


def test_experiment_fit_clips_fills_missing_scenes_from_previous(monkeypatch, tmp_path):
    exp = importlib.import_module("pipeline.experiment")
    monkeypatch.setattr(exp, "config", lambda: {"style": "Soft natural light, calm bed palette."})
    scenes = [{"n": 1, "lines": [1], "prompt": "Macro of skin texture smoothing. Soft natural light, calm bed palette."},
              {"n": 2, "lines": [2], "prompt": "Three glass vials placed one by one. Soft natural light, calm bed palette."},
              {"n": 3, "lines": [3], "prompt": "Suitcase and passport resting on a bed. Soft natural light, calm bed palette."}]
    files = [tmp_path / "Skin_texture_smoothing_1.mp4", tmp_path / "Suitcase_and_passport_on_bed_2.mp4",
             tmp_path / "Suitcase_and_passport_on_bed_3.mp4"]
    clips, fitted, spare = exp.fit_clips(files, scenes)
    assert [c.name for c in spare] == ["Suitcase_and_passport_on_bed_3.mp4"]   # 같은 장면 여러 버전은 하나만, 나머지는 예비
    assert [c and c.name for c in clips] == ["Skin_texture_smoothing_1.mp4", None, "Suitcase_and_passport_on_bed_2.mp4"]
    assert fitted == scenes                                                   # 빠진 장면은 None — 화면은 clip_segments 가 채움


def test_mix_leaves_gaps_for_drawn_lines(monkeypatch, tmp_path):
    exp = importlib.import_module("pipeline.experiment")
    render = importlib.import_module("pipeline.04_render_video")
    monkeypatch.setattr(render, "duration", lambda p: 8.0)
    plan = [p for p in exp.plan_scenes([3.0, 4.0, 2.0]) if p["lines"][0] != 2]   # 2번 줄은 우리 도식(타임라인)
    timeline = [{"start": 0.0}, {"start": 3.0}, {"start": 7.0}]
    segs, _ = exp.clip_segments([tmp_path / "a.mp4", tmp_path / "c.mp4"], plan, fill_gaps=True)(None, timeline, 9.0, tmp_path)
    assert [(s[0] and s[0].name, s[1]) for s in segs] == [("a.mp4", 3.0), (None, 4.0), ("c.mp4", 2.0)]
    ex = importlib.import_module("pipeline.explainer")
    monkeypatch.setattr(ex, "VIDEO_DIR", tmp_path)
    (tmp_path / "a.mp4").write_bytes(b"x")
    (tmp_path / "c.mp4").write_bytes(b"x")
    bg = ex.public_clips("e1", segs)
    assert [b["file"] for b in bg] == ["exp/e1/a.mp4", "", "exp/e1/c.mp4"]


def test_shorts_week_plan_check_review_and_apply(env, monkeypatch):
    sh = importlib.import_module("pipeline.shorts")
    proc = _published("2026-W41-10-rejuran-x", live=False)
    trav = _published("2026-W41-09-bukchon-x", live=False)
    d = common.load_json(trav / "draft.json")
    d["axis"] = "procedure_travel"
    common.save_json(trav / "draft.json", d)
    common.save_json(common.content_dir() / "site" / "schedule.json",
                     {"2026-W41-09-bukchon-x": {"date": "2026-10-14"}, "2026-W41-10-rejuran-x": {"date": "2026-10-16"}})
    assert sh.weeks() == [["2026-W41-09-bukchon-x", "2026-W41-10-rejuran-x"]]
    line = {"voice": "Rejuran bumps usually settle soon after treatment for most people.", "caption": "Usually settles soon"}
    script = {"question": "How long do bumps last?", "lines": [line] * 6, "fact_ids": ["F1"]}
    env.responses["shorts_write"] = {"scripts": [script] * 5}
    env.responses["shorts_review"] = {"ok": True, "issues": [], "ko": ["리쥬란 돌기는 보통 곧 가라앉습니다."] * 6}
    assert sh.make() == ["1주차: 대본 7개"]
    plan = sh.load_plan()
    assert [s["id"] for s in plan["scripts"]] == ["S1-월", "S1-화", "S1-수", "S1-목", "S1-금", "S1-토", "S1-일"]
    assert [(s["type"], s["posts"][0][:11]) for s in plan["scripts"][4:]] == [
        ("procedure", "2026-W41-10"), ("procedure", "2026-W41-09"), ("travel", "2026-W41-09")]  # 시술 5 + 관광 글의 시술 질문 1 + 관광 1
    assert sh.make() == []                                                    # 이미 만든 주는 건너뜀
    msg = sh.list_message()
    assert "1. ✅ S1-월" in msg and "리쥬란 돌기는" in msg
    assert sh.apply("1,2 승인").startswith("✅ S1-월 승인")
    assert sh.list_message().count("✅ S1-") == 5
    bad = sh.check({"lines": [{"voice": "The best clinic gives 90% results.", "caption": "x"}], "fact_ids": []},
                   [{"id": "F1", "text": "3 sessions"}])
    assert any("90" in p for p in bad) and any("fact_ids" in p for p in bad)


def test_shorts_review_message_chunks():
    sh = importlib.import_module("pipeline.shorts")
    parts = sh.chunks("\n\n".join(["x" * 1000] * 7), limit=3000)
    assert len(parts) == 4 and all(len(p) <= 3000 for p in parts)   # 1000자 두 개씩 (구분 줄 포함 3000자 이하)


def test_blog_figures_go_after_their_section_and_only_for_unpublished(env, monkeypatch):
    site = importlib.import_module("pipeline.site")
    body = '<h2 id="a">What is it?</h2><p>One.</p><p>Two.</p><h2 id="b">How does it work?</h2><p>Three.</p>'
    out = site.insert_figures(body, [{"after_heading": "How does it work?", "src": "/fig/x-1.png", "alt": "A diagram",
                                      "caption": "Thought to stimulate collagen", "source": "Source: pmc.ncbi.nlm.nih.gov"},
                                     {"after_heading": "Missing heading", "src": "/fig/x-2.png"}])
    assert out.index("art-fig") > out.index("Three.</p>") and "x-2.png" not in out and 'alt="A diagram"' in out
    fig = importlib.import_module("pipeline.figures")
    live = _published("2026-W41-10-rejuran-x", live=True)
    later = _published("2026-W41-11-later-x", live=False)
    common.save_json(common.content_dir() / "site" / "schedule.json",
                     {"2026-W41-10-rejuran-x": {"date": "2030-01-06", "at": "2030-01-06T07:00:00+09:00"},
                      "2026-W41-11-later-x": {"date": "2030-01-08", "at": "2030-01-08T07:00:00+09:00"}})
    assert [p.name for p in fig.upcoming()] == ["2026-W41-11-later-x"]          # 이미 배포된 글은 건드리지 않는다
    assert fig.headings("# T\n## A\ntext\n## FAQ\n## Sources\n") == ["A"]


def test_single_study_followups_collected_and_closed(env):
    fu = importlib.import_module("pipeline.followups")
    assert fu.single_study({"kind": "sessions", "text": "In a Korean randomized controlled trial, the protocol was 3 treatments."})
    assert not fu.single_study({"kind": "mechanism", "text": "A systematic review found promising outcomes."})
    assert not fu.single_study({"kind": "travel", "text": "One study of tourists found crowds peak at noon."})
    path = _published("2026-W41-10-rejuran-x", live=False)
    d = common.load_json(path / "draft.json")
    d["facts"] = [{"id": "F9", "kind": "sessions", "text": "In a Korean randomized controlled trial, 3 sessions were used.", "url": "u"}]
    common.save_json(path / "draft.json", d)
    fu.scan()
    key = next(iter(fu.load()["items"]))
    assert f"[{key}]" in fu.prompt_block()
    later = _published("2026-W42-01-followup-x", live=False)
    d2 = common.load_json(later / "draft.json")
    d2["topic"] = {**d2.get("topic", {}), "followup_of": key}
    common.save_json(later / "draft.json", d2)
    fu.scan()
    assert fu.load()["items"][key]["status"] == "done" and fu.prompt_block() == "(none)"


def test_review_message_attaches_blog_figures(env):
    review = importlib.import_module("pipeline.03_review")
    fig = importlib.import_module("pipeline.figures")
    path = _published("2026-W45-01-thermage-x", state="drafts", live=False)
    d = common.load_json(path / "draft.json")
    d["content_type"] = "procedure"
    common.save_json(path / "draft.json", d)
    assert [p.name for p in fig.in_review()] == ["2026-W45-01-thermage-x"]      # 시술 글 → 검수 전에 그림
    (path / "figures").mkdir()
    (path / "figures" / "fig1.png").write_bytes(b"png")
    common.save_json(path / "figures.json", {"figures": [{"file": "fig1.png"}], "blog_hash": fig.blog_hash(path)})
    assert fig.in_review() == []
    msg = review.list_message("drafts", compact=True)
    assert "🖼 그림 1개 첨부" in msg and "fig1.png" in msg and "MEDIA:" in msg
    d["blog"]["markdown"] += " changed"                                      # 수정 요청으로 본문이 바뀌면 다시 만든다
    common.save_json(path / "draft.json", d)
    assert fig.stale(path)


def test_claude_login_expiry_notifies_once_and_pauses_claude_steps(env, monkeypatch):
    worker = importlib.import_module("pipeline.worker")
    err = llm.ClaudeAuthExpired("Claude 로그인 만료: OAuth session expired")
    first = worker.mark_auth_down(err)
    assert first and "claude setup-token" in first
    assert worker.mark_auth_down(err) is None                                   # 두 번째부터는 조용히
    assert worker.claude_auth_down()                                            # 30분 안에는 확인 호출도 안 함
    st = common.load_json(worker.auth_file())
    st["checked_at"] = "2000-01-01T00:00:00+00:00"
    common.save_json(worker.auth_file(), st)
    assert worker.claude_auth_down() is False and not worker.auth_file().exists()  # 가짜 LLM 이 답하면 복구
    assert llm.AUTH_WORDS.search("Failed to authenticate: OAuth session expired and could not be refreshed")


def test_blog_figures_need_human_approval(env, monkeypatch):
    site = importlib.import_module("pipeline.site")
    fig = importlib.import_module("pipeline.figures")
    path = _published("2026-W41-11-later-x", live=False)
    common.save_json(common.content_dir() / "site" / "schedule.json",
                     {"2026-W41-11-later-x": {"date": "2030-01-08", "at": "2030-01-08T07:00:00+09:00"}})
    (path / "figures").mkdir()
    (path / "figures" / "fig1.png").write_bytes(b"png")
    common.save_json(path / "figures.json", {"figures": [{"file": "fig1.png", "after_heading": "A", "caption": "c"}],
                                             "blog_hash": fig.blog_hash(path)})
    out = common.content_dir() / "out"
    post = {"path": path, "slug": "later"}
    assert site.copy_figures(post, out) == [] and [p.name for p in fig.pending()] == [path.name]  # 승인 전엔 안 나간다
    asked = fig.ask_message()
    assert "[블로그 그림 승인]" in asked and "MEDIA:" in asked and "fig1.png" in asked
    assert fig.ask_message() == ""                                              # 같은 그림은 다시 묻지 않는다
    assert "승인" in fig.apply("그림 1 승인")[0]
    assert len(site.copy_figures(post, out)) == 1 and fig.pending() == []
    (path / "figures" / "fig1.png").write_bytes(b"changed")                     # 승인 뒤 바뀌면 무효
    assert site.copy_figures(post, out) == [] and len(fig.pending()) == 1
    assert fig.ask_message()
    fig.apply("전체 빼기")
    assert fig.pending() == [] and site.copy_figures(post, out) == []
    with pytest.raises(fig.FigureError):
        fig.apply("9 승인")


def test_social_seal_blocks_edited_text(env):
    social = importlib.import_module("pipeline.social")
    item = {"status": "ready", "fact_ids": ["F1"], "channels": {"threads": {"text": "a", "posted": None},
                                                               "x": {"text": "b", "reply": None, "posted": None}}}
    item["seal"] = social.seal_of(item)
    assert social.sealed(item)
    item["channels"]["threads"]["text"] = "made up"
    assert not social.sealed(item)
    assert social.repeated_opening("Cabin effects aren't noticeable until 3 to 4 hours.\nLow cabin effects aren't noticeable until 3-4 hours.\n· x")
    assert not social.repeated_opening("Flying home after a laser?\nStudies of cabin air suggest dryness builds slowly.")
    assert (social.with_opener("Hook\nCabin effects aren't noticeable until 3-4 hours.\n· x", "Cabin effects aren't noticeable until 3 to 4 hours.")
            == "Cabin effects aren't noticeable until 3 to 4 hours.\n· x")


def test_figure_visual_check_drops_bad_figure(env, monkeypatch):
    fig = importlib.import_module("pipeline.figures")
    path = _published("2026-W41-11-later-x", live=False)
    monkeypatch.setattr(fig, "plan", lambda p: [{"kind": "timeline", "after_heading": "A", "alt": "a", "label": "l", "note": "n"},
                                                {"kind": "timeline", "after_heading": "B", "alt": "b", "label": "l", "note": "n"}])
    monkeypatch.setattr(fig, "render", lambda beat, out: (out.write_bytes(b"png"), out)[1])
    monkeypatch.setattr(fig, "visual_check", lambda p, png, f: ["text overlaps"] if f["after_heading"] == "A" else [])
    assert [f["after_heading"] for f in fig.make(path)] == ["B"]
    assert not (path / "figures" / "fig1.png").exists() and (path / "figures" / "fig2.png").exists()
    assert llm.stage_config("figure_check")["provider"] == llm.CLAUDE_CLI


@pytest.mark.parametrize("text,args", [
    ("1,3 승인", ["pipeline.03_review", "apply", "1,3 승인"]),
    ("1번 승인", ["pipeline.03_review", "apply", "1 승인"]),
    ("전체 승인", ["pipeline.03_review", "apply", "전체 승인"]),
    ("W41-07 승인", ["pipeline.03_review", "apply", "W41-07 승인"]),
    ("재확인 2 승인", ["pipeline.03_review", "apply", "2 승인", "--confirm"]),
    ("2 수정: 첫 문단\n둘째 줄", ["pipeline.03_review", "apply", "2 수정: 첫 문단\n둘째 줄"]),
    ("1 승인\n2 폐기", ["pipeline.03_review", "apply", "1 승인\n2 폐기"]),
    ("승인글 2 폐기", ["pipeline.03_review", "apply", "2 폐기", "--stage", "approved"]),
    ("그림 1,2 승인", ["pipeline.figures", "apply", "1,2 승인"]),
    ("숏폼 1,3 승인", ["pipeline.shorts", "apply", "1,3 승인"]),
    ("1,3,4", ["pipeline.worker", "request-drafts", "--pick", "1,3,4"]),
    ("오늘 스레드 올려", ["pipeline.social", "post", "오늘", "threads"]),
    ("오늘 2번째 스레드 올려", ["pipeline.social", "post", "오늘#2", "threads"]),
    ("1 오늘 스레드 올려", ["pipeline.social", "post", "오늘#1", "threads"]),
    ("3 스레드 올려", ["pipeline.social", "post", "3", "threads"]),
    ("https://x.com/Skinboundkorea/status/123?s=35", ["pipeline.social", "done", "오늘", "x", "https://x.com/Skinboundkorea/status/123?s=35"]),
    ("3 게시 완료 x https://x.com/a/status/9", ["pipeline.social", "done", "3", "x", "https://x.com/a/status/9"]),
    ("https://www.threads.com/@a/post/Abc", ["pipeline.social", "done", "오늘", "threads", "https://www.threads.com/@a/post/Abc"]),
])
def test_telegram_router_fixed_commands(text, args):
    router = importlib.import_module("pipeline.telegram_router")
    assert router.parse(text)["args"] == args


@pytest.mark.parametrize("text", ["좋아요", "다 괜찮아", "왜 오늘 sns 안 올라와?", "1번 글 어때?", "전체 승인해도 될까?",
                                  "재확인 전체 승인", "스레드 올리는 방법 좀 자세히 알려줘 어떻게 하는 건지 궁금해요 정말로요"])
def test_telegram_router_unclear_messages_never_run_commands(text):
    assert importlib.import_module("pipeline.telegram_router").parse(text) is None


def test_telegram_chat_proposes_only_and_needs_yes(env):
    router = importlib.import_module("pipeline.telegram_router")
    cfg = llm.stage_config("telegram_chat")
    assert cfg["provider"] == llm.CLAUDE_CLI and cfg["tools"] == []
    calls = []
    router.run = lambda args: calls.append(args) or "x"
    env.responses["telegram_chat"] = {"reply": "2번을 뺍니다", "commands": ["1,3 승인", "rm -rf content", "지어낸 글 올려"]}
    out = router.handle("2번 빼고 다 승인")
    assert "실행할까요" in out and "1,3 승인" in out and "rm -rf" not in out
    assert not [a for a in calls if a[:2] == ["pipeline.03_review", "apply"]]    # 아직 실행 안 함
    router.handle("응")
    assert ["pipeline.03_review", "apply", "1,3 승인"] in calls
    calls.clear()
    assert router.handle("응") != "x" or not calls or all(a[1] in ("schedule", "list") for a in calls)  # 두 번 실행되지 않는다
    assert not [a for a in calls if a[:2] == ["pipeline.03_review", "apply"]]


def test_telegram_chat_cancel_and_other_message_drop_pending(env):
    router = importlib.import_module("pipeline.telegram_router")
    calls = []
    router.run = lambda args: calls.append(args) or "x"
    env.responses["telegram_chat"] = {"reply": "", "commands": ["오늘 스레드 올려"]}
    router.handle("오늘 글 스레드에 부탁해")
    assert "취소" in router.handle("취소")
    assert not [a for a in calls if a[:2] == ["pipeline.social", "post"]]
    router.handle("오늘 글 스레드에 부탁해")
    router.handle("블로그 일정")
    assert not router._pending_file().exists()
    assert not [a for a in calls if a[:2] == ["pipeline.social", "post"]]


def test_telegram_chat_read_only_runs_now_and_blocks_fake_posts(env):
    router = importlib.import_module("pipeline.telegram_router")
    calls = []
    router.run = lambda args: calls.append(args) or "일정"
    env.responses["telegram_chat"] = {"reply": "일정입니다", "commands": ["블로그 일정"]}
    assert "일정" in router.handle("언제 나가는지 궁금해")
    env.responses["telegram_chat"] = {"reply": "[오늘의 SNS 글] 지어낸 글", "commands": []}
    assert "지어낸" not in router.handle("다음 글 줘")


def test_telegram_evidence_has_no_secrets_or_env(env, tmp_path):
    router = importlib.import_module("pipeline.telegram_router")
    assert router.scrub("x access_token=abc123 y") == "x *** y"
    assert "2026-W45-02-skin-booster-price-ranges-korea-vs-the-u" in router.scrub("2026-W45-02-skin-booster-price-ranges-korea-vs-the-u")
    assert "AIzaSyD" not in router.scrub("key AIzaSyD012345678901234567890123456789")
    assert "flying-after-skin-treatment-korea-timing-guide" in router.scrub("flying-after-skin-treatment-korea-timing-guide")
    assert "CANARY" not in router.evidence()


def test_social_resolve_today_slot(env):
    social = importlib.import_module("pipeline.social")
    today = social.now_kst().date().isoformat()
    common.save_json(social.daily_file(), {today: {"key": "a", "kind": "fact"}, f"{today}#2": {"key": "b", "kind": "angle"}})
    assert social.resolve("오늘#1") == social.Ref("a", "fact") and social.resolve("오늘#2") == social.Ref("b", "angle")
    with pytest.raises(social.SocialError):
        social.resolve("오늘#3")


@pytest.mark.parametrize("text,chunks", [
    ("1 승인하고 오늘 스레드 올려", ["1 승인", "오늘 스레드 올려"]),
    ("1 승인\n2 폐기\n오늘 스레드 올려", ["1 승인\n2 폐기", "오늘 스레드 올려"]),
    ("2 수정: 첫 문단 고쳐\n3\n둘째 줄\n오늘 스레드 올려", ["2 수정: 첫 문단 고쳐\n3\n둘째 줄", "오늘 스레드 올려"]),
    ("그림 1 승인, 블로그 일정", ["그림 1 승인", "블로그 일정"]),
    ("1 승인\n이거 괜찮아?", None),
    ("다 괜찮아", None),
])
def test_telegram_router_splits_commands_in_order(text, chunks):
    assert importlib.import_module("pipeline.telegram_router").split_commands(text) == chunks


def test_telegram_router_runs_in_order_and_stops_on_failure(env):
    router = importlib.import_module("pipeline.telegram_router")
    ran = []
    router.run = lambda args: ran.append(args[-1]) or ("❓ 안 됨" if "2 폐기" in args else "ok")
    out = router.handle("1 승인하고 그림 1 승인\n2 폐기\n오늘 스레드 올려")
    assert ran == ["1 승인", "1 승인", "2 폐기"]
    assert "실행 안 한 명령" in out and "오늘 스레드 올려" in out


def test_reddit_room_routes_commands_and_replies(env, monkeypatch):
    router = importlib.import_module("pipeline.telegram_router")
    worker = importlib.import_module("pipeline.worker")
    rd = _reddit_env(monkeypatch)
    sent = []
    monkeypatch.setattr(worker, "hermes_send", REAL_HERMES_SEND)
    monkeypatch.setattr(worker, "_hermes_send_once", lambda text, target=None: (sent.append((target, text)), True)[1])
    monkeypatch.delenv("SKIN_REDDIT_DELIVER", raising=False)
    monkeypatch.delenv("SKIN_TG_ORIGIN", raising=False)
    assert router.room() == "" and router.wrong_room(router.parse("레딧 기준")) == ""      # 방을 나누지 않으면 예전 그대로
    monkeypatch.setenv("SKIN_REDDIT_DELIVER", "telegram:-1009")
    monkeypatch.setenv("SKIN_TG_ORIGIN", "telegram:-1009")
    assert router.room() == "reddit"
    assert "Reddit 전용" in router.run_one("1 승인") and "Reddit 전용" in router.run_one("3번 보여줘")
    assert router.run_one("도움말").startswith("[Reddit 방 명령어]") and "검수:" not in router.run_one("도움말")
    assert router.wrong_room(router.parse("레딧 기준")) == "" and router.wrong_room(router.parse("언급 목록")) == ""
    router.reply_to("답")
    assert sent[-1] == ("telegram:-1009", "답")                                          # 답장은 온 방으로
    monkeypatch.setenv("SKIN_TG_ORIGIN", "telegram:555")
    assert router.room() == "main" and "Reddit 방에서" in router.run_one("레딧 기준")
    assert "Reddit 방에" in router.handle("https://www.reddit.com/r/x/comments/abc/y/ question")
    monkeypatch.setenv("SKIN_REDDIT_DELIVER", "telegram:-1009:7")                         # 포럼 주제
    monkeypatch.setenv("SKIN_TG_ORIGIN", "telegram:-1009:7")
    assert router.room() == "reddit"
    monkeypatch.setenv("SKIN_TG_ORIGIN", "telegram:-1009:3")
    assert router.room() == "main"

    _reddit_items(rd, ("testsub", "Can I fly?"))                                       # Reddit 메시지는 Reddit 방으로
    rd.allow("testsub", False)
    _reddit_answers(rd, monkeypatch)
    sent.clear()
    assert rd.send(rd.draft(1)) == "✅ 보냈습니다" and {t for t, _ in sent} == {"telegram:-1009:7"} and len(sent) == 2
    monkeypatch.delenv("SKIN_REDDIT_DELIVER")
    sent.clear()
    rd.send(rd._item(rd.load(), 1))
    assert {t for t, _ in sent} == {None}                                               # 없으면 기본 방


def test_skin_router_plugin_reads_origin_room():
    import importlib.util
    spec = importlib.util.spec_from_file_location("skin_router_plugin", Path(__file__).parent.parent / "hermes/plugins/skin-router/__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    class Source:
        def __init__(self, **kw):
            self.__dict__.update(kw)
    assert plugin._origin(Source(chat_id=-1001234)) == "telegram:-1001234"
    assert plugin._origin(Source(chat_id="-1001234", thread_id=7)) == "telegram:-1001234:7"
    assert plugin._origin(Source(chat=Source(id=42))) == "telegram:42"
    assert plugin._origin(Source()) == "" and plugin._origin(Source(chat_id="abc")) == ""
    assert plugin._source_keys(Source(platform="telegram", user_id=1)) == "platform,user_id"   # 진단용: 이름만


def test_faq_schema_reads_bold_questions_and_table_refs_stay_in_cells():
    site_mod = importlib.import_module("pipeline.site")
    md = ("## How long?\nText.\n\n## FAQ\n\n**How many sessions will I need?**\nThree sessions two weeks apart [F1].\n\n"
          "**Does it hurt?**\nMost people describe mild discomfort.\n\n**Note** not a question.\n\n## Sources\nx")
    faq = site_mod.extract_faq(md)
    assert [f["q"] for f in faq] == ["How many sessions will I need?", "Does it hurt?"]
    assert faq[0]["a"] == "Three sessions two weeks apart."
    assert site_mod.extract_faq("## FAQ\n\n### Is it safe?\nAsk your doctor.\n")[0]["q"] == "Is it safe?"
    walk = site_mod.extract_faq("### FAQ\n\n**Can I walk?**\nYes.\n\n### Sources\n**Why?**\nNo.\n")
    assert [f["q"] for f in walk] == ["Can I walk?"]
    facts =[{"id": "F1", "url": "https://pubmed.ncbi.nlm.nih.gov/1/", "source_title": "A | B study", "kind": "medical"}]
    md2, _ = site_mod._numbered_sources("| Option | Downtime |\n|---|---|\n| Toning | 1 day [F1] |\n", facts)
    out = site_mod.render_markdown(md2)
    assert out.count("<td>") == 2 and "A &#124; B study" in out
    assert '<div class="tscroll"><table>' in out and "</table></div>" in out  # 휴대폰: 넓은 표는 상자 안에서 가로 스크롤


def test_waitlist_form_on_neutral_posts_only_with_privacy_note(site_env, sponsored, tmp_path, monkeypatch):
    """대기 명단 (2026-11-10): 추적기 주소가 있을 때만 양식, 스폰서 글엔 없음, 2027 표시·연결 안 함 문구·개인정보 안내."""
    site_env.responses["blog"] = blog(FAQ_BLOG)
    neutral = make_draft(site_env)
    review_mod.review(common.content_dir("drafts") / neutral, fetch=ok_fetch)
    _approve(site_env, neutral)
    dist = tmp_path / "dist"
    site_mod.build()  # TRACKER_URL 없음 → 받을 곳이 없으니 양식도 페이지도 없다
    assert 'id="waitlist"' not in (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert not (dist / "waitlist").exists()
    assert "waiting list" not in (dist / "privacy" / "index.html").read_text(encoding="utf-8")

    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    site_mod.build()
    post = (dist / "rejuran" / "index.html").read_text(encoding="utf-8")
    assert '<form method="post" action="https://go.example/w">' in post
    assert 'name="page" value="/rejuran/"' in post and 'name="agree" value="yes" required' in post
    assert "Planned for 2027" in post and "we do not arrange consultations or bookings" in post
    assert post.index('id="waitlist"') < post.index('class="sources"')
    values = re.findall(r'<option value="([^"]+)"', post)
    logic = (common.ROOT / "tracker" / "src" / "logic.js").read_text(encoding="utf-8")
    assert all(f'"{v}"' in logic for v in values) and values  # 양식 값 = 추적기가 받는 값
    privacy = (dist / "privacy" / "index.html").read_text(encoding="utf-8")
    assert 'id="waitlist"' in privacy and "We do not give it to clinics" in privacy
    for rel in ("waitlist/index.html", "waitlist/thanks/index.html"):
        assert '<meta name="robots" content="noindex">' in (dist / rel).read_text(encoding="utf-8")
    assert "/waitlist/" not in (dist / "sitemap.xml").read_text(encoding="utf-8")
    assert 'href="/waitlist/">Booking help (2027)' in (dist / "index.html").read_text(encoding="utf-8")

    cfg = {**common.load_yaml("site.yaml"), "domain": "skinbound.example"}
    sponsor_post = {"slug": "ad", "date": "2026-11-10T00:00:00+09:00",
                    "draft": {"id": "x", "content_type": "procedure", "facts": [], "sponsor": sponsors_mod.validate(SPONSOR),
                              "blog": {"title": "Ad", "markdown": "Body."}}}
    assert 'id="waitlist"' not in site_mod.render_post(cfg, sponsor_post)
    monkeypatch.setattr(site_mod, "config", lambda: {**cfg, "waitlist": {"enabled": False}})
    site_mod.build()
    assert 'id="waitlist"' not in (dist / "rejuran" / "index.html").read_text(encoding="utf-8")


def test_waitlist_report_line_has_counts_only(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    today = date.today()
    data = {"total": 3, "by_day": [{"day": (today - timedelta(days=30)).isoformat(), "n": 1}, {"day": today.isoformat(), "n": 2}],
            "by_country": [{"country": "US", "n": 2}, {"country": "", "n": 1}], "by_timing": [], "by_source": [],
            "rows": [{"email": "a@example.com", "created_at": "t", "timing": "unsure", "country": "US", "source": "instagram", "page": "/x/"}]}
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None: data)
    assert tracker_mod.waitlist_lines(7) == ["📮 대기 명단 3명 (최근 7일 +2) · US 2, ? 1"]
    out = tracker_mod.waitlist_export(tmp_path / "w.csv")
    assert out.read_text(encoding="utf-8").splitlines()[1] == "a@example.com,t,unsure,US,instagram,/x/"
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None: {"total": 0})
    assert tracker_mod.waitlist_lines(7) == []  # 아직 없으면 조용히


def _threads_api(monkeypatch, tmp_path, fail: bool = False):
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("THREADS_TOKEN_FILE", str(tmp_path / "tok" / "threads.json"))
    sent = []

    def fake_http(method, url, params=None, headers=None, body=None):
        if "refresh_access_token" in url:
            return {"access_token": "tok"}
        if url.endswith("/me"):
            return {"id": "42", "username": "skinboundkorea"}
        if url.endswith("/42/threads"):
            if fail:
                raise social_mod.SocialError("POST /v1.0/42/threads → 500: boom")
            sent.append(params["text"])
            return {"id": "c1"}
        if url.endswith("/threads_publish"):
            return {"id": "p1"}
        return {"permalink": f"https://www.threads.net/@skinboundkorea/post/p{len(sent)}"}
    monkeypatch.setattr(social_mod, "_http", fake_http)
    return sent


def test_threads_posts_automatically_without_ai_label_and_x_is_off(env, tmp_path, monkeypatch):
    """2026-11-10: 칸마다 승인 없이 Threads 게시, 끝줄에 AI-assisted 없음, X 줄은 메시지에 없음."""
    env.responses["social"] = SOCIAL
    path = _published()
    with monkeypatch.context() as m:  # 설정을 끄기 전에 만들어 둔 글 (AI-assisted 끝줄)
        real = social_mod.settings
        m.setattr(social_mod, "settings", lambda: {**real(), "ai_label": True})
        social_mod.compose(path)
    stored = common.load_json(path / "social.json")["items"]
    assert "AI-assisted" in stored["link"]["channels"]["threads"]["text"]
    assert "x.com/intent" not in social_mod.list_message() and "스레드 올려" not in social_mod.list_message()  # 토큰 없음 → 작성 링크만, X 는 없음

    sent = _threads_api(monkeypatch, tmp_path)
    msg = social_mod.daily_message(MONDAY)
    assert msg.startswith("[Threads 자동 게시 1/2] 10/12(월) · 새 글 소개 — What is Rejuran?")
    assert msg.endswith("https://www.threads.net/@skinboundkorea/post/p1") and "x.com" not in msg
    assert sent[0].endswith("Full guide with sources: https://skinboundkorea.com/what-is-rejuran/") and "AI-assisted" not in sent[0]
    item = common.load_json(path / "social.json")["items"]["link"]
    assert item["channels"]["threads"]["posted"]["url"].endswith("/p1") and social_mod.sealed(item)  # 끝줄을 바꾼 뒤 지문도 다시
    assert social_mod.daily_message(MONDAY.replace(hour=15)) == "" and len(sent) == 1   # 칸마다 한 번
    evening = social_mod.daily_message(MONDAY.replace(hour=20))
    assert evening.startswith("[Threads 자동 게시 2/2]") and sent[1].endswith("Source: pubmed.ncbi.nlm.nih.gov · Not medical advice")
    assert social_mod.post(path, "threads") .startswith("이미 게시됨")                     # 같은 글을 두 번 올리지 않는다


def test_threads_auto_post_failure_is_reported_not_retried(env, tmp_path, monkeypatch):
    env.responses["social"] = SOCIAL
    path = _published()
    social_mod.compose(path)
    assert "AI-assisted" not in json.dumps(common.load_json(path / "social.json"))        # 새로 만든 글엔 처음부터 없음
    _threads_api(monkeypatch, tmp_path, fail=True)
    msg = social_mod.daily_message(MONDAY)
    assert msg.startswith("⚠️ Threads 자동 게시 실패") and "500: boom" in msg and "'오늘 스레드 올려'" in msg
    assert social_mod.daily_message(MONDAY.replace(hour=10)) == ""                        # 같은 칸을 다시 올리지 않는다
    assert common.load_json(path / "social.json")["items"]["link"]["channels"]["threads"]["posted"] is None
    sent = _threads_api(monkeypatch, tmp_path)                                            # 사람이 확인하고 다시
    monkeypatch.setattr(social_mod, "now_kst", lambda: MONDAY.replace(hour=11))
    assert "threads 게시 기록" in social_mod.post("오늘", "threads") and len(sent) == 1


# ---- 올리브영 제휴 글 (2026-11-10) ----

aff_mod = importlib.import_module("pipeline.affiliates")
OY = "https://global.oliveyoung.com/product/detail?prdtNo="


def _skincare(draft_id="2026-W47-03-ceramide", created="2026-11-12T00:00:00+00:00", state="approved", markdown=None, **extra):
    facts = [{"id": "F1", "kind": "other", "text": "Ceramides support the barrier.", "url": "https://pubmed.ncbi.nlm.nih.gov/1/", "source_title": "Study"},
             {"id": "F2", "kind": "other", "text": "A ceramide lotion.", "url": OY + "GA210911943", "source_title": "ILLIYOON Ceramide Ato Lotion 334ml | OLIVE YOUNG Global"},
             {"id": "F3", "kind": "other", "text": "A sun cream.", "url": OY + "GA210610738&dispCatNo=1", "source_title": "Dr.G Green Mild Up Sun+ 50mL - OLIVE YOUNG Global"},
             {"id": "F4", "kind": "other", "text": "Not cited.", "url": OY + "GA999999999", "source_title": "Uncited | OLIVE YOUNG Global"}]
    md = markdown or ("Ceramides help [F1].\n\n| Product | Criterion |\n|---|---|\n| Lotion [F2] | ceramides |\n\nAlso a sunscreen [F3] and the lotion again [F2].\n")
    draft = {"id": draft_id, "content_type": "skincare", "created_at": created, "facts": facts,
             "blog": {"title": "Ceramide picks", "slug": draft_id[-8:], "markdown": md, "meta_description": "d"}, **extra}
    path = common.content_dir(state) / draft_id
    common.save_json(path / "draft.json", draft)
    return path, draft


def test_affiliate_products_come_only_from_cited_olive_young_pages(env):
    _path, draft = _skincare()
    items = aff_mod.products(draft)
    assert [(i["id"], i["name"]) for i in items] == [("GA210911943", "ILLIYOON Ceramide Ato Lotion 334ml"),
                                                     ("GA210610738", "Dr.G Green Mild Up Sun+ 50mL")]  # 인용 순서·중복 제거, 인용 안 된 F4 제외
    assert aff_mod.global_url("GA210911943") == OY + "GA210911943&rwardCode=SKINBOUND82&utm_source=influencers"
    assert aff_mod.applies(draft)
    assert not aff_mod.applies({**draft, "created_at": "2026-10-20T00:00:00+00:00"})        # 이미 있던 글은 그대로
    assert not aff_mod.applies({**draft, "content_type": "procedure"})
    assert not aff_mod.applies({**draft, "sponsor": {"id": "glow"}})
    assert aff_mod.us_target("GA210911943") == "https://us.oliveyoung.com/"                 # US 링크 없음 → US 몰 첫 화면
    assert aff_mod.us_price("GA210911943") is None


def test_affiliate_post_has_disclosure_top_and_above_links_and_us_only_price(env, site_env, tmp_path, monkeypatch):
    _skincare()
    _skincare("2026-W43-01-old", created="2026-10-20T00:00:00+00:00")                       # since 이전 글: 링크·표시 없음
    real = common.load_yaml
    monkeypatch.setattr(aff_mod, "load_yaml", lambda n: {"products": {"GA210911943": {
        "url": "https://click.linksynergy.com/deeplink?id=x", "price": 18, "as_of": "2026-12-01"}}} if n == "oliveyoung_us.yaml" else real(n))
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []

    def fake_request(method, path, body=None, query=None):
        made.append(body)
        return {"code": f"oy{len(made)}", "url": f"https://go.example/oy{len(made)}"}
    monkeypatch.setattr(tracker_mod, "_request", fake_request)
    site_mod.build()
    dist = tmp_path / "dist"
    post = (dist / "ceramide" / "index.html").read_text(encoding="utf-8")
    top, buy, body = post.index("Affiliate disclosure:"), post.index('id="where-to-buy"'), post.index("Ceramides help")
    assert post.index("<h1>") < top < body < buy                                         # 제목 바로 아래 + 본문 뒤 구매 링크
    assert buy < post.index(aff_mod.DISCLOSURE_LINKS) < post.index("https://go.example/oy1")   # 링크 바로 위
    assert "We earn a commission when you buy through them." in post and "may earn" not in post   # 단정형
    assert 'href="https://go.example/oy1?s=blog" rel="sponsored nofollow noopener"' in post
    assert '<span data-geo-us hidden> · US price $18.00 at Olive Young US (as of Dec 2026)</span>' in post and "loc=US" in post
    assert "not to the United States" in post and "5% off" in post
    assert [b.get("target_us") for b in made] == ["https://click.linksynergy.com/deeplink?id=x", "https://us.oliveyoung.com/"]
    assert all("rwardCode=SKINBOUND82" in b["target_url"] for b in made)
    old = (dist / "3-01-old" / "index.html").read_text(encoding="utf-8")
    assert "where-to-buy" not in old and "Affiliate" not in old
    md = (dist / "ceramide" / "index.md").read_text(encoding="utf-8")
    assert "> Affiliate disclosure:" in md and "- [ILLIYOON Ceramide Ato Lotion 334ml](https://go.example/oy1?s=blog)" in md
    assert "Affiliate links</span>" in (dist / "index.html").read_text(encoding="utf-8")   # 목록 카드에도 표시
    links = common.load_json(common.content_dir() / "site" / "tracked_links.json")
    assert links["_oy:2026-W47-03-ceramide:GA210911943"]["kind"] == "affiliate"
    monkeypatch.setattr(aff_mod, "load_yaml", lambda n: {"affiliates": {"oliveyoung": {"enabled": False}}} if n == "site.yaml" else real(n))
    site_mod.build()                                                                         # 끄면 링크·표시가 모두 빠진다
    assert "Affiliate" not in (dist / "ceramide" / "index.html").read_text(encoding="utf-8")


def test_affiliate_rules_and_first_posts_go_to_a_person(env, monkeypatch):
    rules = common.read_prompt("_rules")
    assert "global.oliveyoung.com/product/detail?prdtNo=" in rules and "Do not write prices" in rules
    assert "do not use affiliate or shop links" not in rules
    review = importlib.import_module("pipeline.03_review")
    monkeypatch.setattr(common, "load_yaml", lambda n, _o=common.load_yaml:
                        {"review": {"trust_stage": 4}} if n == "channels.yaml" else _o(n))
    path, _ = _skincare("2026-W47-03-new", state="drafts")
    common.save_json(path / "review.json", {"grade": "pass", "always_human": [], "findings": []})
    for i in range(3):
        _skincare(f"2026-W4{i}-03-done{i}")
    assert review.auto_candidates() == []                                                   # 제휴 글 3편뿐 → 4편째도 사람
    _skincare("2026-W46-03-done3")
    assert [p.name for p in review.auto_candidates()] == ["2026-W47-03-new"]


def test_publish_slots_fix_one_type_per_weekday(env, monkeypatch):
    assert common.load_yaml("site.yaml")["publish_schedule"]["slots"] == {"mon": "info", "tue": "before_you_book",
                                                                          "wed": "procedure_travel", "thu": "procedure_travel",
                                                                          "fri": "skincare"}
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: {"days": [0, 1, 2, 3, 4], "hour": 7,
                                                              "slots": {0: "info", 1: "before_you_book", 2: "procedure_travel",
                                                                        3: "procedure_travel", 4: "skincare"}})
    monkeypatch.setattr(site_mod, "now_kst", lambda: datetime(2026, 11, 14, 11, 0, tzinfo=site_mod.KST))   # 토요일
    _skincare("2026-W47-03-sk", created="2026-11-13T00:00:00+00:00")
    _published("2026-W47-01-proc", live=False)
    path, draft = _skincare("2026-W47-02-trip", created="2026-11-13T01:00:00+00:00")
    common.save_json(path / "draft.json", {**draft, "content_type": "procedure_travel"})
    _skincare("2026-W47-04-sk2", created="2026-11-13T02:00:00+00:00")
    path, draft = _skincare("2026-W47-05-byb", created="2026-11-13T03:00:00+00:00")
    common.save_json(path / "draft.json", {**draft, "content_type": "how_to"})
    path, draft = _skincare("2026-W47-06-trip2", created="2026-11-13T04:00:00+00:00")
    common.save_json(path / "draft.json", {**draft, "content_type": "procedure_travel"})
    site_mod.collect_posts()
    sched = common.load_json(site_mod.schedule_file())
    assert {k: v["date"] for k, v in sched.items()} == {
        "2026-W47-01-proc": "2026-11-16", "2026-W47-02-trip": "2026-11-18",
        "2026-W47-03-sk": "2026-11-20", "2026-W47-04-sk2": "2026-11-27",                   # 화장품 둘째 편은 다음 주 금요일
        "2026-W47-05-byb": "2026-11-17",                                                    # 이용 가이드는 화요일 (2026-11-26)
        "2026-W47-06-trip2": "2026-11-19"}                                                  # 여행 둘째 편은 목요일 (2026-12-24)
    assert site_mod.slot_group({"content_type": "sponsored", "sponsor": {"id": "g"}}) is None


def test_affiliate_report_lines_count_clicks_and_flag_dead_products(env, monkeypatch):
    links = {"_oy:2026-W47-03-a:GA1": {"kind": "affiliate", "code": "oy1", "product": "GA1", "product_name": "Lotion", "draft_id": "2026-W47-03-a", "title": "Ceramide picks"},
             "_oy:2026-W47-03-a:GA2": {"kind": "affiliate", "code": "oy2", "product": "GA2", "product_name": "Sun", "draft_id": "2026-W47-03-a", "title": "Ceramide picks"},
             "_oy:2026-W48-03-b:GA2": {"kind": "affiliate", "code": "oy3", "product": "GA2", "product_name": "Sun", "draft_id": "2026-W48-03-b", "title": "SPF guide"},
             "_registry:x": {"kind": "registry", "code": "r1"}}
    common.save_json(common.content_dir() / "site" / "tracked_links.json", links)
    assert set(aff_mod.tracked()) == {k for k in links if k.startswith("_oy")}
    rows = [{"code": "oy1", "clicks": 3, "country": "SG", "is_bot": 0}, {"code": "oy1", "clicks": 2, "country": "US", "is_bot": 0},
            {"code": "oy3", "clicks": 1, "country": "CA", "is_bot": 0}, {"code": "oy2", "clicks": 9, "country": "SG", "is_bot": 1},
            {"code": "r1", "clicks": 5, "country": "SG", "is_bot": 0}]
    lines = aff_mod.click_lines(rows, aff_mod.tracked())
    assert lines[0] == "🛍 올리브영 구매 링크: 제휴 글 2편 · 클릭 6 (글로벌몰 4 · 미국→US 몰 2)"   # 봇·다른 링크 제외
    assert lines[1] == "  상위: Lotion 5, Sun 1"
    status = {"GA1": {"status": "ok", "name": "Lotion"}, "GA2": {"status": "gone"}}
    result = aff_mod.check(fetch=lambda pid: status[pid], pause=0)
    assert [(x["id"], x["status"], x["posts"]) for x in result["items"]] == [("GA1", "ok", ["Ceramide picks"]), ("GA2", "gone", ["Ceramide picks", "SPF guide"])]
    out = aff_mod.check_lines(common.load_json(aff_mod.check_file()))
    assert out[0] == "🛍 구매 링크 점검: 제품 2개 — 판매 중 1 · 사라짐 1"
    assert "사라짐: Sun (GA2) — 글: Ceramide picks, SPF guide" in out[1] and "그대로 둡니다" in out[-1]


def test_affiliate_product_status_reads_sale_codes(monkeypatch):
    import io
    replies = {}

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(aff_mod.urllib.request, "urlopen", lambda req, timeout=0: Resp(replies[json.loads(req.data)["prdtNo"]]))
    replies.update({"A": b"", "B": json.dumps({"product": {"prdtNameEn": "Lotion", "sellStatCode": "10", "tempOutOfStockYn": "N",
                                                             "optionList": [{"sellStatCode": "10", "tempOutOfStockYn": "Y"}, {"sellStatCode": "10", "tempOutOfStockYn": "N"}]}}).encode(),
                    "C": json.dumps({"product": {"prdtNameEn": "Gel", "sellStatCode": "10", "tempOutOfStockYn": "N",
                                                 "optionList": [{"sellStatCode": "10", "tempOutOfStockYn": "Y"}]}}).encode(),
                    "D": json.dumps({"product": {"prdtNameEn": "Old", "sellStatCode": "20"}}).encode()})
    assert aff_mod.product_status("A") == {"status": "gone"}
    assert aff_mod.product_status("B") == {"status": "ok", "name": "Lotion"}          # 옵션 하나라도 판매 중
    assert aff_mod.product_status("C")["status"] == "soldout"                          # 옵션 전부 품절
    assert aff_mod.product_status("D")["status"] == "soldout"                          # 판매 중지


def test_gone_olive_young_product_gets_no_buy_link_and_is_flagged(env, site_env, tmp_path, monkeypatch):
    _skincare()
    monkeypatch.setattr(aff_mod, "product_status", lambda pid: {"status": "gone"} if pid == "GA210610738" else {"status": "ok"})
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None: made.append(body) or {"code": "oy1", "url": "https://go.example/oy1"})
    site_mod.build()
    post = (tmp_path / "dist" / "ceramide" / "index.html").read_text(encoding="utf-8")
    assert "ILLIYOON" in post and "Dr.G Green Mild" not in post.split('id="where-to-buy"')[1].split('</section>')[0]   # 사라진 제품은 구매 링크에서 빠짐
    assert len(made) == 1                                                                   # 추적 링크도 안 만듦
    links = common.load_json(common.content_dir() / "site" / "tracked_links.json")
    assert links["_oy:2026-W47-03-ceramide:GA210610738"]["gone"] is True
    review = importlib.import_module("pipeline.02b_auto_review")
    _path, draft = _skincare("2026-W47-03-other", state="drafts")
    found = review.check_affiliate_products(draft)
    assert [(f.severity, f.quote) for f in found] == [("caution", "Dr.G Green Mild Up Sun+ 50mL")]


# ---- 올리브영 제품명은 실제 페이지에서 (2026-11-12: 검색 결과 제목과 실제 제품이 달랐다) ----

OY_PAGE = " | OLIVE YOUNG Global Clear All Sign In / Sign Up " + QUOTE * 30
OY_HOME = "OLIVE YOUNG Global | Korea's No. 1 Health & Beauty Store Clear All Sign In " + QUOTE * 30


def test_olive_young_source_title_comes_from_the_fetched_page(env):
    assert aff_mod.page_product_name("Bepanthol Derma Face Cream 50mL" + OY_PAGE) == "Bepanthol Derma Face Cream 50mL"
    assert aff_mod.page_product_name(OY_HOME) is None                                       # 없는 제품 = 몰 첫 화면
    assert aff_mod.source_title("https://www.aad.org/a", "AAD", OY_HOME) == "AAD"           # 다른 사이트는 그대로
    pages = {OY + "GA000000001": (200, "Bepanthol Derma Face Cream 50mL" + OY_PAGE), OY + "GA000000002": (200, OY_HOME),
             "https://www.aad.org/a": (200, QUOTE * 30)}
    web.set_fetcher(lambda url: pages.get(url, (0, "")))
    try:
        sources = draft_mod.fetch_sources([{"url": OY + "GA000000001", "title": "ILLIYOON Ceramide Ato Concentrate Cream 150ml - OLIVE YOUNG Global"},
                                           {"url": OY + "GA000000002", "title": "Some Cream - OLIVE YOUNG Global"},
                                           {"url": "https://www.aad.org/a", "title": "AAD"}])
    finally:
        web.set_fetcher(None)
    assert [(s["url"], s["title"]) for s in sources] == [
        (OY + "GA000000001", "Bepanthol Derma Face Cream 50mL | OLIVE YOUNG Global"),               # 검색 결과 제목 대신 실제 제목
        ("https://www.aad.org/a", "AAD")]                                                   # 사라진 제품 페이지는 출처에서 빠짐
    assert aff_mod.same_product("AESTURA Atobarrier 365 Cream 80mL", "AESTURA Atobarrier 365 Cream 80ml")
    assert aff_mod.same_product("ILLIYOON Ceramide Ato Lotion 334ml", "ILLIYOON Ceramide Ato Lotion 334ml (Set/Single)")
    assert not aff_mod.same_product("ILLIYOON Ceramide Ato Concentrate Cream 150ml", "Bepanthol Derma Replenishing Daily Moisture Face Cream 50mL")


def test_buy_link_and_source_list_use_the_real_product_name(env, site_env, tmp_path, monkeypatch):
    _skincare()                                                                             # 출처 제목: ILLIYOON …, Dr.G …
    real = {"GA210911943": "Bepanthol Derma Face Cream 50mL", "GA210610738": "Dr.G Green Mild Up Sun+ 50mL"}
    monkeypatch.setattr(aff_mod, "product_status", lambda pid: {"status": "ok", "name": real[pid]})
    monkeypatch.setenv("TRACKER_URL", "https://go.example")
    monkeypatch.setenv("TRACKER_TOKEN", "x")
    made = []
    monkeypatch.setattr(tracker_mod, "_request", lambda m, p, body=None, query=None:
                        made.append(body) or {"code": f"oy{len(made)}", "url": f"https://go.example/oy{len(made)}"})
    site_mod.build()
    post = (tmp_path / "dist" / "ceramide" / "index.html").read_text(encoding="utf-8")
    assert '>Bepanthol Derma Face Cream 50mL</a>' in post.split('id="where-to-buy"')[1].split("</section>")[0]
    assert "ILLIYOON" not in post                                                           # 링크 이름·출처 목록 어디에도 틀린 이름 없음
    assert ">Bepanthol Derma Face Cream 50mL | OLIVE YOUNG Global</a>" in post              # 출처 목록도 실제 제목
    md = (tmp_path / "dist" / "ceramide" / "index.md").read_text(encoding="utf-8")
    assert "- [Bepanthol Derma Face Cream 50mL](https://go.example/oy1?s=blog)" in md and "ILLIYOON" not in md
    links = common.load_json(common.content_dir() / "site" / "tracked_links.json")
    assert links["_oy:2026-W47-03-ceramide:GA210911943"]["product_name"] == "Bepanthol Derma Face Cream 50mL"
    assert made[0]["label"] == "oliveyoung: Bepanthol Derma Face Cream 50mL"
    saved = common.load_draft(common.content_dir("approved") / "2026-W47-03-ceramide")
    assert saved["facts"][1]["source_title"].startswith("ILLIYOON")                         # 초안 파일은 그대로
    review = importlib.import_module("pipeline.02b_auto_review")
    found = review.check_affiliate_products(saved)
    assert [(f.severity, f.quote) for f in found] == [("caution", "ILLIYOON Ceramide Ato Lotion 334ml")]
    assert "실제: Bepanthol Derma Face Cream 50mL" in found[0].message


# ---- 올리브영 제품 페이지의 전성분 표 (2026-11-14: 화면에서 따로 불러와져 받은 페이지에 없었다 → 표가 전부 "—") ----

def test_olive_young_product_page_gets_its_ingredient_list(monkeypatch):
    class Resp:
        def __init__(self, body): self.body = body
        def read(self, n=-1): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): return False
    rows = [{"codeDtlName": "Content volume or weight", "itemCont": "50ml"},
            {"codeDtlName": "Ideal for", "itemCont": "For all skin types"},
            {"codeDtlName": "Customer Service", "itemCont": "Customer Service: +82-80-000-0000"},
            {"codeDtlName": "Ingredients", "itemCont": "Water, Glycerin,\r\n Panthenol"}]
    asked = []
    monkeypatch.setattr(web.urllib.request, "urlopen", lambda req, timeout=None:
                        asked.append(json.loads(req.data)) or Resp(json.dumps({"description": rows}).encode()))
    info = web.oliveyoung_product_info("GA220514919")
    assert asked == [{"prdtNo": "GA220514919"}]
    assert info == " Product information (Olive Young Global): Content volume or weight: 50ml. Ideal for: For all skin types. Ingredients: Water, Glycerin, Panthenol."
    assert "+82" not in info                                                                 # 연락처 줄은 넣지 않는다

    monkeypatch.setattr(web, "oliveyoung_product_info", lambda pid: f" Product information (Olive Young Global): Ingredients: Water ({pid}).")
    monkeypatch.setattr(web, "_fetch", lambda url: (200, "Bepanthol Cream 50mL | OLIVE YOUNG Global Clear All Sign In " + "menu " * 3000))
    status, text = web.fetch_page("https://global.oliveyoung.com/product/detail?prdtNo=GA220514919&dispCatNo=1")
    assert text.startswith("Bepanthol Cream 50mL | OLIVE YOUNG Global Product information (Olive Young Global): Ingredients: Water (GA220514919). Clear All")
    assert aff_mod.page_product_name(text) == "Bepanthol Cream 50mL"                         # 제목 읽기는 그대로
    status, text = web.fetch_page("https://www.aad.org/a")
    assert "Product information" not in text                                                 # 다른 사이트는 그대로
    assert web.oliveyoung_product_id("https://global.oliveyoung.com/display/page?x=1") is None


# ---- 검수 오탐 (2026-11-14: 보습제 글이 제품명·공식 명단 링크로 ⛔) ----

def test_product_names_and_official_registry_link_are_not_blocked(env):
    facts = [{"id": "F1", "url": "https://www.aad.org/a", "source_title": "AAD", "kind": "other"},
             {"id": "F2", "url": OY + "GA220514919", "kind": "other",
              "source_title": "Bepanthol Derma Replenishing Daily Moisture Face Cream 50mL | OLIVE YOUNG Global"}]
    body = ("Bepanthol Derma Replenishing Daily Moisture Face Cream 50mL lists panthenol [F2]. Ok [F1]. "
            "The Bepanthol Derma Replenishing Daily Moisture Face Cream 50mL list shows no ceramide [F2]. "
            "Registered institutions: https://www.medicalkorea.or.kr/en/registeredhospitals. "
            f"Lumina Derma Clinic is nearby.\n\n{DISCLOSURE}")
    draft = {"facts": facts, "shortform": script(fact_ids=("F1",)), "blog": blog(body)}
    msgs, _ = review_mod.check_rules(draft)
    assert [m.quote for m in msgs if "병원명" in m.message] and all("Lumina Derma" in m.quote for m in msgs if "병원명" in m.message)
    assert not any("출처 목록에 없는 URL" in m.message for m in msgs)
    draft["blog"] = blog(f"See https://example.com/x for more. Ok [F1].\n\n{DISCLOSURE}")
    msgs, _ = review_mod.check_rules(draft)
    assert any("출처 목록에 없는 URL" in m.message for m in msgs)                       # 다른 링크는 여전히 막는다


def test_urls_in_a_revision_note_are_always_source_candidates(env, monkeypatch):
    note = ("Use these products: https://global.oliveyoung.com/product/detail?prdtNo=GA240121573, "
            "https://global.oliveyoung.com/product/detail?prdtNo=GA210610734. and (https://www.aad.org/a) "
            "again https://global.oliveyoung.com/product/detail?prdtNo=GA240121573")
    assert [s["url"] for s in draft_mod.pinned_sources(note)] == [
        "https://global.oliveyoung.com/product/detail?prdtNo=GA240121573",
        "https://global.oliveyoung.com/product/detail?prdtNo=GA210610734",
        "https://www.aad.org/a"]
    assert draft_mod.pinned_sources(None) == [] and draft_mod.pinned_sources("no links") == []
    seen = []
    monkeypatch.setattr(draft_mod, "search_sources", lambda *a, **k: ([{"url": "https://www.fda.gov/x", "title": "FDA"}], []))
    monkeypatch.setattr(draft_mod, "fetch_sources", lambda c, s=None: seen.extend(c) or (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError):
        draft_mod.compose(TOPICS["topics"][0], note)
    assert [c["url"] for c in seen][:2] == ["https://global.oliveyoung.com/product/detail?prdtNo=GA240121573",
                                            "https://global.oliveyoung.com/product/detail?prdtNo=GA210610734"]
    assert seen[-1]["url"] == "https://www.fda.gov/x"                                          # 검색 결과는 그 뒤에


# ---- 개편 2026-11-26: 법령 원문 출처 · seed 출처 · SNS 중단 날짜 ----

def test_law_article_urls_read_through_the_law_api(monkeypatch):
    law_api = importlib.import_module("pipeline.law_api")
    calls = []

    class FakeClient:
        def search(self, name):
            calls.append(("search", name))
            return [law_api.LawSummary("의료법", "1", "M0", "20261112", "20261112"),
                    law_api.LawSummary("의료법 시행규칙", "2", "M1", "20260612", "20260612")]

        def document(self, mst, article):
            calls.append(("document", mst, article))
            return law_api.LawDocument("의료법 시행규칙", "2", "20260612", "20260612",
                                       [law_api.Article(article, "의료기관의 명칭 표시", "제40조(의료기관의 명칭 표시) 4. 개설자가 전문의인 경우")])

    monkeypatch.setattr(law_api, "LawApiClient", FakeClient)
    url = "https://www.law.go.kr/%EB%B2%95%EB%A0%B9/%EC%9D%98%EB%A3%8C%EB%B2%95%EC%8B%9C%ED%96%89%EA%B7%9C%EC%B9%99/%EC%A0%9C40%EC%A1%B0"
    assert web.law_article(url) == ("의료법시행규칙", "40")                        # 퍼센트 인코딩된 한글 주소도
    assert web.law_article("https://www.law.go.kr/법령/의료법/제24조의2") == ("의료법", "24의2")
    assert web.law_article("https://www.law.go.kr/LSW/main.html") is None
    status, text = web.fetch_page(url)
    assert status == 200 and text.startswith("의료법 시행규칙 (시행 20260612)\n제40조(")  # 띄어쓰기 빼고 법령명 맞춤
    assert ("document", "M1", "40") in calls

    class DownClient:
        def __init__(self):
            raise law_api.LawApiError("LAW_API_OC 없음")

    monkeypatch.setattr(law_api, "LawApiClient", DownClient)
    assert web.fetch_page(url) == (0, "")                                          # 조회 실패 → 출처에서 빠진다


def test_seed_sources_go_first_and_short_law_pages_count(env):
    law = "https://www.law.go.kr/법령/의료해외진출및외국인환자유치지원에관한법률/제8조"
    seed = {"seed_id": "reading-a-quote", "sources": [{"url": law, "title": "Act Article 8"}, {"url": "not-a-url", "title": ""}]}
    assert draft_mod.seed_sources(seed) == [{"url": law, "title": "Act Article 8"}]
    assert draft_mod.seed_sources({"sources": [{"url": "https://news.example/a", "title": ""}]}) == []  # Gemini 주제의 근거 주소는 아님
    pages = {law: (200, "의료 해외진출 및 외국인환자 유치 지원에 관한 법률 (시행 20260512)\n제8조(외국인환자의 권익 보호) " + "가" * 300),
             "https://short.example/page": (200, "x" * 300)}
    web.set_fetcher(lambda u: pages.get(u, (404, "")))
    try:
        got = draft_mod.fetch_sources([{"url": law, "title": "Act Article 8"}, {"url": "https://short.example/page", "title": ""}])
    finally:
        web.set_fetcher()
    assert [s["url"] for s in got] == [law]                                        # 법령 조문은 500자 미만이어도, 웹 페이지는 아님


def test_social_stops_after_until_date(env, monkeypatch):
    monkeypatch.setattr(social_mod, "settings", lambda: {"until": "2026-11-30"})
    assert social_mod.active(date(2026, 11, 30)) and not social_mod.active(date(2026, 12, 1))
    monkeypatch.setattr(social_mod, "settings", lambda: {"until": ""})
    assert social_mod.active(date(2027, 1, 1))
    assert str(common.load_yaml("channels.yaml")["text_social"]["until"]) == "2026-11-30"   # 2026-11-26 운영자 결정


def test_new_weekday_slot_starts_on_its_date(env, monkeypatch):
    # 2026-11-26 화요일 칸 추가 — 시작일(12/8) 전 화요일은 게시일이 아니다: 빈 날 알림도, 배정도 없다
    rule = {"days": [0, 1, 2, 4], "hour": 7, "slots": {1: "before_you_book"}, "starts": {1: "2026-12-08"}}
    monkeypatch.setattr(site_mod, "publish_schedule", lambda: rule)
    assert str(common.load_yaml("site.yaml")["publish_schedule"]["starts"]["tue"]) == "2026-12-08"
    assert not site_mod.is_publish_day(rule, date(2026, 12, 1)) and site_mod.is_publish_day(rule, date(2026, 12, 8))
    assert site_mod.is_publish_day(rule, date(2026, 11, 30))
    monkeypatch.setattr(site_mod, "now_kst", lambda: datetime(2026, 11, 30, 18, 30, tzinfo=site_mod.KST))
    assert "12/01" not in site_mod.publish_reminder(datetime(2026, 11, 30, 18, 30, tzinfo=site_mod.KST))
    path, draft = _skincare("2026-W49-07-byb", created="2026-11-27T00:00:00+00:00")
    common.save_json(path / "draft.json", {**draft, "content_type": "how_to"})
    site_mod.collect_posts()
    assert common.load_json(site_mod.schedule_file())["2026-W49-07-byb"]["date"] == "2026-12-08"   # 12/1 이 아니라 첫 화요일 칸
    saturday = datetime(2026, 11, 28, 10, 30, tzinfo=site_mod.KST)
    assert "화 ❌" not in site_mod.weekend_check(saturday, rule, {}, [])


def test_topic_message_groups_candidates_by_weekday(env):
    # 2026-11-26: 요일마다 후보 2개 중 하나 — 번호 = 저장 순서
    topics = topics_mod.by_day(topics_mod.from_seed("2026-W50", 10)["topics"])
    groups = [topics_mod.group_of(t) for t in topics]
    assert groups == sorted(groups, key=["info", "before_you_book", "procedure_travel", "skincare"].index)
    msg = topics_mod.telegram_message("2026-W50", topics)
    assert "📅 월요일 · 시술 정보 — 1 / 2 중 하나" in msg and "📅 화요일 · 병원 이용법 — 3 / 4 중 하나" in msg
    assert "📅 수·목요일 · 시술 × 여행 — 5 / 6 / 7 / 8 중 2개" in msg                  # 2026-12-24: 여행은 두 칸에서 2개
    assert msg.index("화요일") < msg.index("수·목요일") < msg.index("금요일")
    assert msg.split("📅 화요일")[1].split("\n")[1].startswith("3. ")
    assert "(예: 1,3,5,6,9)" in msg
    one = topics_mod.telegram_message("2026-W50", [t for t in topics if topics_mod.group_of(t) != "skincare"] + topics[-1:])
    assert "9번 (후보 1개)" in one
    # 2026-12-03: 앞 주 글이 밀려 와 이미 찬 요일은 그 글을 보여 주고 예시 번호에서 뺀다
    common.save_json(site_mod.schedule_file(), {"2026-W49-02-x": {"date": "2026-12-07", "at": "2026-12-07T07:00:00+09:00"},
                                                "2026-W49-03-y": {"date": "2026-12-01", "at": "2026-12-01T07:00:00+09:00"}})
    msg = topics_mod.telegram_message("2026-W50", topics)
    assert "✅ 12/7 이미 배정: 2026-W49-02-x — 이 요일은 고르지 않아도 됩니다" in msg and "(예: 3,5,6,9)" in msg
    assert msg.count("이미 배정") == 1                                              # 다른 주 글은 안 나온다



def test_weekly_topics_held_on_refill_failure_then_retried(env, monkeypatch):
    from datetime import datetime
    calls = []
    def broken(_):
        calls.append(1)
        raise llm.ClaudeAuthExpired("not logged in")
    monkeypatch.setattr(topics_mod, "refill", broken)
    monkeypatch.setattr(topics_mod.trends, "ensure_fresh", lambda: None)
    week_file = topics_mod.content_dir("topics") / "2026-W50.json"
    msg = topics_mod.weekly("2026-W50", 6, 6)
    assert "아직 보내지 않았습니다" in msg and "claude setup-token" in msg and not week_file.exists()  # 보류 + 할 일 알림
    thu = datetime(2026, 12, 3, 12, 0)
    assert topics_mod.retry_message() == "" and len(calls) == 1                  # 다음 시도 시각(30분 뒤) 전
    assert topics_mod.retry_message(force=True, now=thu) == "" and len(calls) == 2  # 같은 원인 → 다시 알리지 않음
    monkeypatch.setattr(topics_mod, "refill", lambda _: (_ for _ in ()).throw(KeyError("topics")))
    assert "코드 오류" in topics_mod.retry_message(force=True, now=thu)          # 원인이 바뀌면 다시 알림
    monkeypatch.setattr(topics_mod, "refill", lambda _: [])                      # 원인 해결
    assert "주제 후보" in topics_mod.retry_message(force=True, now=thu) and week_file.exists()
    assert not topics_mod.pending_path().exists() and topics_mod.retry_message(force=True) == ""
    # 마감(금 09시)까지 못 고치면 있는 후보로 + 원인
    week_file.unlink()
    monkeypatch.setattr(topics_mod, "refill", broken)
    topics_mod.weekly("2026-W50", 6, 6)
    late = topics_mod.retry_message(force=True, now=datetime(2026, 12, 4, 9, 0))
    assert week_file.exists() and "끝내 실패" in late and not topics_mod.pending_path().exists()
    assert "끝내 실패" not in topics_mod.weekly("2026-W51", 6, None)             # 은행을 안 쓰는 실행은 보충 없음


def test_claude_token_expiry_notice_once_per_step(env, monkeypatch):
    from datetime import date
    w = importlib.import_module("pipeline.worker")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    monkeypatch.setenv("CLAUDE_TOKEN_EXPIRES", "2027-11-26")
    assert w.token_expiry_notice(date(2027, 10, 31)) == ""                       # 한 달 전은 알리지 않음 (7·1일 전만)
    assert "5일 남았습니다" in w.token_expiry_notice(date(2027, 11, 21))
    assert w.token_expiry_notice(date(2027, 11, 22)) == ""                       # 같은 단계는 한 번만
    assert "1일" in w.token_expiry_notice(date(2027, 11, 25))
    assert w.token_expiry_notice(date(2027, 11, 27)) == ""                       # 하루 전에 알렸으면 지난 뒤엔 조용 (실패 시 로그인 만료 알림이 따로)
    monkeypatch.setenv("CLAUDE_TOKEN_EXPIRES", "2027-11-20")                     # 알림 없이 지나간 날짜 → 한 번은 알림
    assert "이미 지났" in w.token_expiry_notice(date(2027, 11, 27))
    monkeypatch.setenv("CLAUDE_TOKEN_EXPIRES", "2028-11-26")                     # 새 토큰 → 처음부터
    assert w.token_expiry_notice(date(2027, 11, 28)) == ""
    monkeypatch.setenv("CLAUDE_TOKEN_EXPIRES", "26/11/2027")
    assert w.token_expiry_notice(date(2027, 11, 25)) == ""                       # 형식 오류는 로그만
