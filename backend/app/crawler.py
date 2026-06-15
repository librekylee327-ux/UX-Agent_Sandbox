import os
import re
import httpx
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from typing import List, Dict, Optional
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

OLLAMA_URL = "http://localhost:11434/api/generate"
_EXPAND_MODEL = "gemma3:4b"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}

# ── Stage별 검색 목적 프롬프트 ─────────────────────────────────────────────────
STAGE_CONFIG = {
    1: {
        "label": "목적 탐지",
        "purpose": "최근 시장에서 대두되는 신규 서비스, 차별화된 비즈니스 모델, 기존 플레이어 미진입 영역, 신규 스타트업/서비스 론칭",
        "exa_category": "news",
    },
    2: {
        "label": "맥락 파악",
        "purpose": "도메인 구조, 시장 플레이어, 기술 스택 분석",
        "exa_category": "research paper",
    },
    3: {
        "label": "사람 이해",
        "purpose": "실사용자 행동 패턴, 사용 시퀀스 사례",
        "exa_category": "tweet",
    },
    4: {
        "label": "추상 진입",
        "purpose": "사용자 피드백, 불만, 감정 반응 원자료",
        "exa_category": "tweet",
    },
    5: {
        "label": "솔루션 도출",
        "purpose": "솔루션 사례, 디자인 패턴, 서비스 개선 레퍼런스",
        "exa_category": "company",
    },
}


# ── Stage 1 쿼리 다각화 ────────────────────────────────────────────────────────

async def _expand_query_stage1(keyword: str) -> List[str]:
    """Ollama(gemma3:4b)로 키워드를 4개의 다각화 쿼리로 확장.
    실패 시 원본 키워드 단독 리스트 반환 (무중단 폴백)."""
    prompt = f"""당신은 시장 조사 전문가입니다.
사용자 키워드: "{keyword}"

이 키워드를 기반으로, 최근 시장에서 대두되는 신규 서비스와 차별화된 비즈니스 모델을 탐지하기 위한
검색 쿼리 4개를 생성하세요.

조건:
- 각 쿼리는 서로 다른 탐색 각도를 가져야 함 (신규 서비스 론칭 / 스타트업 진입 / 차별화 BM / 기술 혁신)
- 한국어 쿼리 2개 + 영어 쿼리 2개
- 각 쿼리는 한 줄, 따옴표 없이 출력
- 반드시 4줄만 출력, 번호나 설명 없이

예시 출력 형식:
AI 투자 에이전트 신규 서비스 스타트업 론칭
로보어드바이저 차별화 비즈니스 모델 신규 진입
AI investment agent new service launch startup
robo-advisor differentiated business model market entrant"""

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(OLLAMA_URL, json={
                "model": _EXPAND_MODEL,
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.4, "num_predict": 200, "num_ctx": 2048},
            })
            resp.raise_for_status()
            raw = resp.json().get("response", "")

        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        # 번호 접두사(1. / 1) / - 등) 제거
        cleaned = []
        for ln in lines:
            ln = re.sub(r"^[\d]+[\.\)]\s*", "", ln)
            ln = re.sub(r"^[-•]\s*", "", ln)
            if ln:
                cleaned.append(ln)

        sub_queries = cleaned[:4]
        if len(sub_queries) < 2:
            return [keyword]

        # 원본 키워드를 첫 번째로 유지 (직접 매칭 보장)
        if keyword not in sub_queries:
            sub_queries.insert(0, keyword)

        return sub_queries
    except Exception:
        return [keyword]


# ── Exa 시맨틱 검색 ────────────────────────────────────────────────────────────

def _get_exa_client():
    from exa_py import Exa
    api_key = os.getenv("EXA_API_KEY")
    if not api_key:
        raise RuntimeError("EXA_API_KEY가 설정되지 않았습니다.")
    return Exa(api_key=api_key)


async def search_exa(keyword: str, stage: int, limit: int = 8) -> List[Dict]:
    """Exa 시맨틱 검색 — 목적 기반 쿼리로 관련 레퍼런스 수집"""
    import asyncio
    cfg = STAGE_CONFIG.get(stage, STAGE_CONFIG[1])

    # Stage 1: 6개월 시간 필터 적용
    start_date: Optional[str] = None
    if stage == 1:
        start_date = (datetime.utcnow() - timedelta(days=180)).strftime("%Y-%m-%d")

    # 한국어 + 영어 쿼리 병렬 실행
    query_ko = f"{keyword} {cfg['purpose']}"
    query_en = _translate_query(keyword, cfg["purpose"])

    if stage == 1:
        # Stage 1 전용: 쿼리 다각화 후 news + company 병렬 실행
        sub_queries = await _expand_query_stage1(keyword)
        sub_limit = max(limit // (len(sub_queries) * 2) + 1, 3)

        gather_tasks = []
        for q in sub_queries:
            gather_tasks.append(_exa_search(q, "news", sub_limit, start_date=start_date))
            gather_tasks.append(_exa_search(q, "company", sub_limit, start_date=start_date))

        results = await asyncio.gather(*gather_tasks, return_exceptions=True)
    else:
        results = await asyncio.gather(
            _exa_search(query_ko, cfg["exa_category"], limit // 2 + 1),
            _exa_search(query_en, cfg["exa_category"], limit // 2 + 1),
            return_exceptions=True,
        )

    merged: List[Dict] = []
    seen_urls: set = set()
    for batch in results:
        if isinstance(batch, list):
            for r in batch:
                if r.get("url") and r["url"] not in seen_urls:
                    seen_urls.add(r["url"])
                    merged.append(r)

    if stage == 1:
        # published_at 내림차순 정렬 (빈 문자열은 맨 뒤)
        def _pub_key(item: Dict) -> str:
            return item.get("published_at") or ""
        merged.sort(key=_pub_key, reverse=True)

    return merged[:limit]


async def _exa_search(query: str, category: str, limit: int, start_date: Optional[str] = None) -> List[Dict]:
    import asyncio
    try:
        loop = asyncio.get_event_loop()
        exa = _get_exa_client()

        def _sync_search():
            kwargs: Dict = dict(
                num_results=limit,
                type="neural",
                category=category,
                text={"max_characters": 1500},
                summary={"query": query},
            )
            if start_date:
                kwargs["start_published_date"] = start_date
            return exa.search_and_contents(query, **kwargs)

        response = await loop.run_in_executor(None, _sync_search)
        results = []
        for r in response.results:
            results.append({
                "title": r.title or "",
                "url": r.url or "",
                "summary": r.summary or (r.text or "")[:300],
                "content": r.text or "",
                "source": "Exa",
                "published_at": r.published_date or "",
            })
        return results
    except Exception as e:
        return [_error("Exa 검색 실패", str(e))]


def _translate_query(keyword: str, purpose: str) -> str:
    """목적별 영문 쿼리 생성 — LLM 없이 키워드 기반 변환"""
    purpose_en_map = {
        "최근 시장에서 대두되는 신규 서비스, 차별화된 비즈니스 모델, 기존 플레이어 미진입 영역, 신규 스타트업/서비스 론칭": "emerging service differentiated business model market disruption startup new entrant",
        "도메인 구조, 시장 플레이어, 기술 스택 분석": "market analysis domain structure technology stack",
        "실사용자 행동 패턴, 사용 시퀀스 사례": "user behavior pattern usage research",
        "사용자 피드백, 불만, 감정 반응 원자료": "user feedback complaints pain points",
        "솔루션 사례, 디자인 패턴, 서비스 개선 레퍼런스": "UX design pattern solution case study",
    }
    purpose_en = purpose_en_map.get(purpose, "")
    return f"{keyword} {purpose_en}".strip()


# ── Platum RSS (한국 스타트업 전용, 유지) ──────────────────────────────────────

async def search_platum(keyword: str, limit: int = 4) -> List[Dict]:
    feed_url = "https://platum.kr/feed"
    results = []
    try:
        async with httpx.AsyncClient(timeout=10, headers=HEADERS, follow_redirects=True, verify=False) as client:
            resp = await client.get(feed_url)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            channel = root.find("channel")
            if not channel:
                return results
            kw_lower = keyword.lower()
            for item in channel.findall("item"):
                title = (item.findtext("title") or "").strip()
                link  = (item.findtext("link") or "").strip()
                desc  = BeautifulSoup(item.findtext("description") or "", "lxml").get_text(" ", strip=True)
                if kw_lower and kw_lower not in title.lower() and kw_lower not in desc.lower():
                    continue
                results.append({
                    "title": title,
                    "url": link,
                    "summary": desc[:300],
                    "content": desc[:1500],
                    "source": "Platum",
                    "published_at": (item.findtext("pubDate") or "").strip(),
                })
                if len(results) >= limit:
                    break
    except Exception as e:
        results.append(_error("Platum 수집 실패", str(e)))
    return results


# ── URL 직접 스크래핑 (Playwright — JS 렌더링 지원) ───────────────────────────

def _parse_html(html: str, url: str) -> Dict:
    soup = BeautifulSoup(html, "lxml")

    title = (soup.title.string if soup.title else "") or ""
    if not title:
        og = soup.find("meta", property="og:title")
        title = og["content"] if og and og.get("content") else url

    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        tag.decompose()

    meta = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", property="og:description")
    meta_desc = meta["content"] if meta and meta.get("content") else ""

    candidates = [
        soup.find("article"),
        soup.find("main"),
        soup.find("div", class_=lambda c: c and "content" in c.lower()),
    ]
    main = next((el for el in candidates if el and len(el.get_text(strip=True)) > 200), None)
    body = main or (soup.body if soup.body else None)
    content_text = " ".join(body.get_text(" ", strip=True).split())[:5000] if body else ""

    return {
        "title": title.strip(), "url": url,
        "summary": meta_desc[:300] if meta_desc else content_text[:300],
        "content": content_text,
        "source": url.split("/")[2] if "/" in url else url,
        "published_at": "",
    }


async def scrape_url(url: str) -> Dict:
    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.set_extra_http_headers({
                    "User-Agent": HEADERS["User-Agent"],
                    "Accept-Language": HEADERS["Accept-Language"],
                })
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(3000)
                html = await page.content()
            finally:
                await browser.close()
        return _parse_html(html, url)
    except Exception as e:
        return _error("스크래핑 실패", str(e), url=url)


# ── 통합 검색 ──────────────────────────────────────────────────────────────────

async def search_by_stage(keyword: str, stage: int, limit: int = 8) -> List[Dict]:
    import asyncio
    exa_results, platum_results = await asyncio.gather(
        search_exa(keyword, stage, limit=limit),
        search_platum(keyword, limit=2),
        return_exceptions=True,
    )

    combined: List[Dict] = []
    seen_urls: set = set()
    for batch in [exa_results, platum_results]:
        if isinstance(batch, list):
            for r in batch:
                url = r.get("url", "")
                if url and url in seen_urls:
                    continue
                seen_urls.add(url)
                combined.append(r)

    return combined


# ── 자연어 검색 ────────────────────────────────────────────────────────────────

_VOC_KEYWORDS = {"불편", "voc", "피드백", "후기", "리뷰", "불만", "민원", "complaint", "feedback", "pain"}
_PAPER_KEYWORDS = {"논문", "연구", "학술", "academic", "research", "paper", "study"}
_COMPANY_KEYWORDS = {"기업", "회사", "스타트업", "saas", "b2b"}
_TIME_RE = re.compile(r"최근|최신|올해|요즘|이번\s*년")


def _detect_category(query: str, stage: int = 1) -> str:
    q = query.lower()
    if any(kw in q for kw in _VOC_KEYWORDS):
        return "tweet"
    if any(kw in q for kw in _PAPER_KEYWORDS):
        return "research paper"
    if any(kw in q for kw in _COMPANY_KEYWORDS):
        return "company"
    return STAGE_CONFIG.get(stage, STAGE_CONFIG[1])["exa_category"]


def _detect_start_date(query: str) -> Optional[str]:
    if _TIME_RE.search(query):
        return (datetime.utcnow() - timedelta(days=180)).strftime("%Y-%m-%d")
    return None


async def _exa_search_nl(query: str, category: str, limit: int, start_date: Optional[str]) -> List[Dict]:
    import asyncio
    try:
        loop = asyncio.get_event_loop()
        exa = _get_exa_client()

        def _sync():
            kwargs: Dict = dict(
                num_results=limit,
                type="neural",
                category=category,
                text={"max_characters": 1500},
                summary={"query": query},
            )
            if start_date:
                kwargs["start_published_date"] = start_date
            return exa.search_and_contents(query, **kwargs)

        response = await loop.run_in_executor(None, _sync)
        return [
            {
                "title": r.title or "",
                "url": r.url or "",
                "summary": r.summary or (r.text or "")[:300],
                "content": r.text or "",
                "source": "Exa",
                "published_at": r.published_date or "",
            }
            for r in response.results
        ]
    except Exception as e:
        return [_error("Exa 검색 실패", str(e))]


async def search_natural(query: str, stage: int = 1, limit: int = 8) -> List[Dict]:
    """Natural language query → auto-detect category & time filter → Exa neural search."""
    category = _detect_category(query, stage)
    start_date = _detect_start_date(query)
    return await _exa_search_nl(query, category, limit, start_date)


# ── 하위 호환 ──────────────────────────────────────────────────────────────────

async def search_news(keyword: str, stage: int = 1, limit: int = 8) -> List[Dict]:
    return await search_by_stage(keyword, stage, limit=limit)


async def search_ddg(keyword: str, stage: int = 1, limit: int = 8) -> List[Dict]:
    return await search_by_stage(keyword, stage, limit=limit)


async def enrich_from_news(service: str, fact_hint: str, limit: int = 2) -> str:
    """팩트 컨텍스트 기반 관련 뉴스 검색 → 요약 텍스트 반환. 실패 시 빈 문자열."""
    try:
        query = f"{service} {fact_hint[:80]}".strip()
        start_date = (datetime.utcnow() - timedelta(days=180)).strftime("%Y-%m-%d")
        results = await _exa_search(query, "news", limit, start_date=start_date)
        lines = []
        for r in results[:limit]:
            title = r.get("title", "")
            summary = (r.get("summary") or r.get("content", ""))[:200].strip()
            if title:
                lines.append(f"{title}: {summary}" if summary else title)
        return " / ".join(lines) if lines else ""
    except Exception:
        return ""


# TYPE별 맞춤 쿼리 템플릿 — 팩트 특성에 따른 3개 검색 각도
_ENRICHMENT_QUERIES: Dict[str, List[str]] = {
    "TYPE A": [  # 행동 비관행
        "{service} {hint} 사례 전략",
        "{service} 비즈니스 모델 차별화 신규 진입",
        "{service} {hint} market differentiation",
    ],
    "TYPE B": [  # 구조 변화
        "{service} 시장 구조 변화 트렌드",
        "{service} industry disruption new entrant competitive landscape",
        "{hint} 산업 재편 구조적 원인",
    ],
    "TYPE C": [  # 사용자 이상치
        "{service} 사용자 행동 패턴 연구",
        "{service} user retention engagement behavior",
        "{hint} 사용자 반응 피드백 사례",
    ],
    "TYPE D": [  # 수익/비용 이상
        "{service} 수익 모델 비용 구조 전략",
        "{service} monetization pricing revenue model",
        "{hint} 수익화 사례 비용 구조",
    ],
}
_DEFAULT_ENRICHMENT_QUERIES: List[str] = [
    "{service} {hint} 분석 사례",
    "{service} 비즈니스 전략 시장 동향",
    "{service} {hint} market analysis",
]


async def enrich_fact_context(
    service: str,
    fact_type: str,
    fact_hint: str,
) -> str:
    """팩트 TYPE별 맞춤 3개 쿼리를 병렬 실행해 3000-5000자 컨텍스트 번들 반환.
    로컬 LLM의 5Why 심층 추론에 필요한 구체적 사례/구조/도메인 맥락을 공급하는 Agent 2."""
    import asyncio

    hint = fact_hint[:80].strip()
    templates = _ENRICHMENT_QUERIES.get(fact_type.strip(), _DEFAULT_ENRICHMENT_QUERIES)
    queries = [
        t.format(service=service, hint=hint)
        for t in templates
    ]

    start_date = (datetime.utcnow() - timedelta(days=365)).strftime("%Y-%m-%d")

    search_tasks = [
        _exa_search(q, "news", 3, start_date=start_date)
        for q in queries
    ]
    raw_results = await asyncio.gather(*search_tasks, return_exceptions=True)

    seen_urls: set = set()
    merged: List[Dict] = []
    for batch in raw_results:
        if not isinstance(batch, list):
            continue
        for r in batch:
            url = r.get("url", "")
            if not url or url in seen_urls or r.get("error"):
                continue
            seen_urls.add(url)
            merged.append(r)

    if not merged:
        return ""

    # 상위 5건을 구조화된 컨텍스트 번들로 조합
    lines: List[str] = []
    for i, r in enumerate(merged[:5], 1):
        title = r.get("title", "").strip()
        summary = (r.get("summary") or "")[:200].strip()
        content = (r.get("content") or "")[:400].strip()
        if not title:
            continue
        block = f"[관련 맥락 {i}] {title}"
        if summary:
            block += f"\n요약: {summary}"
        if content:
            block += f"\n내용: {content}"
        lines.append(block)

    return "\n\n".join(lines)


# ── 유틸 ──────────────────────────────────────────────────────────────────────

def _error(title: str, detail: str, url: str = "") -> Dict:
    return {
        "error": detail, "title": title, "url": url,
        "summary": "", "content": "", "source": "", "published_at": "",
    }
