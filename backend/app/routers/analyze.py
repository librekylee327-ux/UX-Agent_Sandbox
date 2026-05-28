import asyncio
import uuid
import re
import json
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
import httpx

from app.database import get_db
from app.models import Reference, Fact, FiveWhys, FactSynthesis
from app.crawler import enrich_fact_context

router = APIRouter(prefix="/api/analyze", tags=["analyze"])

OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "gemma3:12b"  # Stage 2: 5Why 추론 (품질 우선)
FAST_MODEL = "gemma3:4b"      # Stage 1: 팩트 추출 (속도 우선)


class AnalyzeRequest(BaseModel):
    project_id: str
    stage: int = 1
    ref_ids: Optional[list[str]] = None
    model: str = DEFAULT_MODEL
    auto_save: bool = True


def _ref_block(refs: list) -> str:
    block = ""
    for i, r in enumerate(refs, 1):
        parts = [f"[레퍼런스 {i}]", f"제목: {r.title}"]
        if r.source:
            parts.append(f"출처: {r.source}")
        if r.content and r.content.strip():
            parts.append(f"내용: {r.content[:800]}")
        block += "\n".join(parts) + "\n\n---\n\n"
    return block


# ── Stage 1: 팩트 추출 전용 프롬프트 (빠른 모델, 5Why 없음) ─────────────────
def build_extraction_prompt(refs: list) -> str:
    return f"""당신은 UX 기획 분석가입니다. 레퍼런스에서 UX 기획에 유의미한 팩트를 추출하세요.

이 레퍼런스가 어떤 서비스(제품/플랫폼/스타트업)에 관한 내용인지 먼저 파악하라.

먼저 레퍼런스 전체 내용을 1~2문장으로 요약하고, 이후 팩트를 추출하세요.

[SUMMARY]
이 레퍼런스의 핵심 내용 요약 (1~2문장)
[/SUMMARY]

3-Gate 판정:
- Gate1(도메인 맥락): 특정 서비스/산업의 실제 현상인가?
- Gate2(차별성): 비관행적이거나 예상치 못한 패턴인가? 신규 시장 진입 또는 차별화된 수익/배포 모델이 존재하는가?
- Gate3(구조적 인과성): 구조적 원인을 역추론할 수 있는 단서인가?

등급: S/A(Gate1+2+3) / B(Gate2+3) / C(Gate1만) / 노이즈(미통과 → 출력 안 함)
유형: TYPE A(행동 비관행) / TYPE B(구조 변화) / TYPE C(사용자 이상치) / TYPE D(수익/비용 이상)

[FACT]
서비스명: [서비스명]
팩트: [관찰된 구체적 사실 한 문장]
통과게이트: [Gate1, Gate2, Gate3 중 해당]
등급: [S/A/B/C]
유형: [TYPE A/B/C/D]
분류근거: [레퍼런스의 어떤 구체적 내용이 이 등급·유형 판정의 근거가 됐는지 한 문장]
[/FACT]

반드시 위 형식으로만 출력하세요. 노이즈 팩트는 제외하고 추가 설명은 쓰지 마세요.

레퍼런스:
{_ref_block(refs)}"""


def parse_ref_summary(text: str) -> str:
    m = re.search(r"\[SUMMARY\](.*?)(?:\[/SUMMARY\]|(?=\[FACT\]))", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    return ""


# ── Stage 2: 5Why 순차 체인 추론 프롬프트 ────────────────────────────────────
def build_why_prompt(
    fact: str,
    service: str,
    *,
    fact_type: str = "",
    reference_summary: str = "",
    reference_content: str = "",
    context_bundle: str = "",
) -> str:
    meta_lines = []
    if service:
        meta_lines.append(f"서비스: {service}")
    if reference_content:
        meta_lines.append(f"레퍼런스 원문: {reference_content}")
    if context_bundle:
        meta_lines.append(f"관련 맥락:\n{context_bundle}")
    if fact_type:
        meta_lines.append(f"유형: {fact_type}")
    if reference_summary:
        meta_lines.append(f"레퍼런스 요약: {reference_summary}")
    meta_block = ("\n".join(meta_lines) + "\n") if meta_lines else ""
    domain_label = service if service else "이 팩트의 도메인"
    return f"""UX 기획 분석가다. 아래 팩트를 5단계 추상화 상승 체인으로 추론하라.
이 작업은 인과 소급이 아니라 추상화 상승이다. 각 단계는 이전 단계의 프레임을 탈출해야 한다.

{meta_block}팩트: {fact}

## 규칙

### Q 작성 규칙
- Q1: 이 팩트의 주체(서비스명)와 관찰된 행위를 반드시 포함한 구체적 의문. 이 팩트를 모르는 사람은 만들 수 없는 질문이어야 한다.
- Q2: A1에서 드러난 핵심 단어나 개념을 Q2에 포함해야 한다. 이 도메인의 보편 궤도와 이 팩트의 이격에 집중.
- Q3: A2의 구조를 도메인 외부 언어로 추상화할 때 제기되는 의문. 서비스명·기술명·도메인 용어 완전 금지.
- Q4: A3의 패턴이 속하는 인간·조직·시스템의 보편 역학에 대한 의문.
- Q5: A4의 경향에서 불변 원리를 추출하는 의문.

### A 작성 규칙 (핵심)
- A{"{n}"}은 Q{"{n}"}에 없는 새로운 관찰·구조·역학을 서술한다.
- Q를 paraphrase하거나 Q의 단어를 그대로 재사용하면 실패다.
- A를 읽었을 때 Q를 몰라도 독립적으로 의미가 통해야 한다.
- A3·A4·A5에 서비스명·기술명·도메인 용어가 남아 있으면 더 높은 층위로 재추상화하라.

### 단서 작성 규칙
- [단서]: 이 팩트에서 5Why 체인의 출발점이 될 구조적 이격 포인트를 한 문장으로 서술.
- 단순 사실 묘사 금지. 보편 궤도 대비 이격, 또는 비관행적 선택을 식별.

### 핵심인사이트
- A5에서 파생된 보편 원리. A1~A4의 요약 금지.
- [{domain_label}] 맥락을 제거해도 독립적으로 참인 명제여야 한다.

인사이트등급: S(체인 전체 성립·보편 원리 독립) / A(4단계) / B(3단계) / C(2단계 이하)
→ 반드시 S, A, B, C 중 하나만 출력.

마크다운 금지. 아래 형식 그대로 출력하라. 빈 항목은 없어야 한다.

[단서]
Q1:
A1:
Q2:
A2:
Q3:
A3:
Q4:
A4:
Q5:
A5:
핵심인사이트:
인사이트등급:"""


# ── Legacy: 비스트리밍 /facts 엔드포인트용 통합 프롬프트 ────────────────────
def build_prompt(refs: list) -> str:
    return f"""당신은 UX 기획 전문 분석가입니다. 아래 레퍼런스에서 UX 기획에 유의미한 팩트를 추출하고 5Why 추론을 수행합니다.

## LAYER 1: 3-Gate 팩트 판정

각 레퍼런스에서 후보 팩트를 식별하고 아래 3개의 게이트를 순서대로 검토하세요.

Gate 1 (도메인 맥락 가치): 특정 서비스/산업 도메인에서 관찰된 실제 현상인가? 일반 상식이 아닌 특정 맥락에서 의미가 있는가?
Gate 2 (차별성): 비관행적이거나 예상치 못한 패턴인가? 당연하거나 예측 가능한 결과가 아닌가?
Gate 3 (구조적 인과성): 더 깊은 구조적 원인을 역추론할 수 있는 단서를 포함하는가? 5Why 추론의 출발점이 될 수 있는가?

판정 결과:
- Gate 1+2+3 모두 통과 → S/A등급 유의미한 팩트
- Gate 2+3만 통과 → B등급 후보
- Gate 1만 통과 → C등급 보류
- 모두 미통과 → 노이즈 (출력하지 않음)

팩트 유형 분류:
- TYPE A (행동 비관행 팩트): 사용자나 서비스가 일반적 패턴에서 벗어난 행동을 보임
- TYPE B (구조 변화 팩트): 시장/산업/서비스 구조가 변화하는 신호
- TYPE C (사용자 행동 이상치 팩트): 예상치 못한 사용자 반응이나 행동 패턴
- TYPE D (수익/비용 구조 이상 팩트): 비관행적 수익화 모델이나 비용 구조 패턴

## LAYER 2: 5Why 순차 추론

유의미한 팩트(Gate 통과)에 대해 아래 순서로 순차 추론합니다.
각 Why의 답변이 다음 Why의 출발점이 됩니다.

Why1(서비스 시각): "이 서비스는 왜 이 선택을 하는가?"
Why2(산업 시각): "왜 기존 플레이어들은 Why1의 선택을 하지 않았는가(또는 못했는가)?"
Why3(사용자 시각): "왜 사용자는 이 방식(Why1/2의 결과)을 수용하거나 선택하는가?"
Why4(구조 시각): "이 선택(Why1)이 가능한 선행 조건은 무엇인가?"
Why5(확장 시각): "이 구조(Why4)는 지속 가능한가? 다른 도메인으로 이전 가능한가?"

인사이트 등급: S(Why1~5 전체) / A(Why1~3 이상) / B(맥락 보완 필요) / C(Why2 이하)

## 출력 형식

[FACT QUALIFIED]
서비스명: [서비스 또는 출처명]
팩트: [관찰 가능한 구체적 사실 한 문장]
통과게이트: [예: Gate1, Gate2, Gate3]
등급: [S/A/B/C]
유형: [TYPE A/B/C/D]
Why1(서비스): [추론 내용]
Why2(산업): [추론 내용]
Why3(사용자): [추론 내용]
Why4(구조): [추론 내용]
Why5(확장): [추론 내용]
인사이트등급: [S/A/B/C]
[/FACT QUALIFIED]

반드시 위 형식으로만 출력하세요. 서두, 설명, 요약 등 다른 텍스트를 추가하지 마세요.

레퍼런스:
{_ref_block(refs)}"""


def _parse_block(block: str, field_keys: list[str]) -> dict:
    data: dict = {}
    current_key: Optional[str] = None
    current_val: list[str] = []
    for line in block.splitlines():
        line = line.strip()
        if not line:
            continue
        matched = False
        for key in field_keys:
            if line.startswith(key + ":"):
                if current_key:
                    data[current_key] = " ".join(current_val).strip()
                current_key = key
                current_val = [line[len(key) + 1:].strip()]
                matched = True
                break
        if not matched and current_key:
            current_val.append(line)
    if current_key:
        data[current_key] = " ".join(current_val).strip()
    return data


def _make_fact_entry(data: dict) -> Optional[dict]:
    fact_text = re.sub(r'\s*3-Gate\s*판정\s*:[\s\S]*', '', data.get("팩트", "")).strip()
    if not fact_text or len(fact_text) < 5:
        return None
    grade = data.get("등급", "")
    fact_type = data.get("유형", "")
    service = data.get("서비스명", "")
    parts = []
    if grade:
        parts.append(f"{grade}등급")
    if fact_type:
        parts.append(fact_type)
    prefix = f"[{' '.join(parts)}]" if parts else ""
    service_tag = f"[{service}] " if service else ""
    return {
        "content": f"{prefix} {service_tag}{fact_text}".strip(),
        "grade": grade,
        "fact_type": fact_type,
        "service": service,
        "raw_fact": fact_text,
        "gates": data.get("통과게이트", ""),
        "classification_reason": data.get("분류근거", ""),
    }


def parse_extracted_facts(text: str) -> list[dict]:
    """Stage 1 출력 파싱: [FACT]...[/FACT] — 닫힘 태그 없어도 허용"""
    facts = []
    field_keys = ["서비스명", "팩트", "통과게이트", "등급", "유형", "분류근거"]
    # [FACT] 기준으로 분리 → 각 청크를 [/FACT] 또는 다음 [FACT] 전까지 파싱
    parts = re.split(r"\[FACT\]", text)
    for part in parts[1:]:
        block = re.split(r"\[/FACT\]|\[FACT\]", part)[0]
        entry = _make_fact_entry(_parse_block(block.strip(), field_keys))
        if entry:
            facts.append(entry)
    return facts


_BOUNDARY = r'(?=\[단서\]|Q\d\s*:|A\d\s*:|핵심인사이트\s*:|인사이트등급\s*:|\Z)'


def _clean_val(v: str) -> str:
    v = v.strip()
    v = re.sub(r'\*\*', '', v)         # 마크다운 볼드 제거
    v = re.sub(r'^<|>$', '', v)        # 앞뒤 꺾쇠 제거
    v = re.sub(r'^\[.*?\]$', '', v)    # [placeholder] 제거
    v = re.sub(r'\[/?CHAIN\]', '', v)
    return v.strip()


def parse_whys(text: str) -> dict:
    """Stage 2 출력 파싱 — regex 기반, 포맷 내성 강화"""
    # [CHAIN] 태그 있으면 내부만 사용, 없으면 전체 텍스트
    cm = re.search(r'\[CHAIN\](.*?)(?:\[/CHAIN\]|\Z)', text, re.DOTALL)
    body = cm.group(1) if cm else text

    # [단서] 블록 추출 (Q1 이전에 위치)
    clue_m = re.search(r'\[단서\]\s*(.*?)' + _BOUNDARY, body, re.DOTALL)
    clue = _clean_val(clue_m.group(1)) if clue_m else ""

    # Q1~Q5, A1~A5를 경계 lookahead로 추출
    qs: dict[int, str] = {}
    as_: dict[int, str] = {}
    for m in re.finditer(r'Q(\d)\s*:\s*(.*?)' + _BOUNDARY, body, re.DOTALL):
        idx = int(m.group(1))
        val = _clean_val(m.group(2))
        if val and idx not in qs:
            qs[idx] = val
    for m in re.finditer(r'A(\d)\s*:\s*(.*?)' + _BOUNDARY, body, re.DOTALL):
        idx = int(m.group(1))
        val = _clean_val(m.group(2))
        if val and idx not in as_:
            as_[idx] = val

    chain = []
    for i in range(1, 6):
        q = qs.get(i, "")
        a = as_.get(i, "")
        if q or a:
            chain.append({"q": q, "a": a})

    # 핵심인사이트
    im = re.search(r'핵심인사이트\s*:\s*(.*?)(?=인사이트등급\s*:|\Z)', body, re.DOTALL)
    insight = _clean_val(im.group(1)) if im else ""

    # 인사이트등급 — S/A/B/C 또는 한국어("높음"/"중"/"낮음") 모두 허용
    _GRADE_KO = {
        "높음": "S", "높": "S", "상": "S",
        "중높": "A", "중상": "A",
        "중": "B", "보통": "B",
        "낮음": "C", "낮": "C", "하": "C",
    }
    gm = re.search(r'인사이트등급\s*:\s*(\S+)', body, re.IGNORECASE)
    insight_grade = ""
    if gm:
        raw_grade = gm.group(1).strip().rstrip(".")
        if raw_grade.upper() in ("S", "A", "B", "C"):
            insight_grade = raw_grade.upper()
        else:
            insight_grade = _GRADE_KO.get(raw_grade, "")

    whys = {f"Why{i + 1}": item["a"] for i, item in enumerate(chain) if item.get("a")}

    return {"chain": chain, "insight": insight, "insight_grade": insight_grade, "whys": whys, "clue": clue}


def parse_facts(text: str) -> list[dict]:
    """Legacy: [FACT QUALIFIED]...[/FACT QUALIFIED] 파싱"""
    facts = []
    field_keys = [
        "서비스명", "팩트", "통과게이트", "등급", "유형",
        "Why1(서비스)", "Why2(산업)", "Why3(사용자)", "Why4(구조)", "Why5(확장)", "인사이트등급",
    ]
    for block in re.findall(r"\[FACT QUALIFIED\](.*?)\[/FACT QUALIFIED\]", text, re.DOTALL):
        data = _parse_block(block, field_keys)
        entry = _make_fact_entry(data)
        if not entry:
            continue
        whys = {wk: data[wk] for wk in field_keys[5:10] if data.get(wk, "").strip()}
        entry["whys"] = whys
        entry["insight_grade"] = data.get("인사이트등급", "")
        facts.append(entry)

    if not facts:
        for line in text.splitlines():
            line = line.strip()
            m = re.match(r"^(?:팩트\s*\d+[:：]|-|\d+[.):])\s*(.+)", line)
            if m:
                c = m.group(1).strip()
                if c and len(c) > 5:
                    facts.append({"content": c, "grade": "", "fact_type": "", "service": "",
                                  "raw_fact": c, "whys": {}, "insight_grade": "", "gates": ""})
    return facts


def build_synthesis_prompt(all_items: list) -> str:
    """전체 팩트셋 → 크로스-팩트 메타 인사이트 프롬프트"""
    fact_lines = []
    for i, item in enumerate(all_items, 1):
        f = item["f_data"]
        w = item.get("why_data") or {}
        chain = w.get("chain", [])
        a3 = chain[2]["a"] if len(chain) > 2 else ""
        a5 = chain[4]["a"] if len(chain) > 4 else ""
        insight = w.get("insight", "")
        fact_lines.append(
            f"[팩트 {i}] 서비스={f.get('service','')} 유형={f.get('fact_type','')}\n"
            f"팩트: {f.get('raw_fact','')}\n"
            f"A3(패턴): {a3}\n"
            f"A5(공리): {a5}\n"
            f"인사이트: {insight}"
        )
    body = "\n\n".join(fact_lines)
    n = len(all_items)
    return f"""당신은 UX 기획 전략가다. 아래 {n}개의 팩트-5Why 분석 결과를 전체적으로 검토하라.

{body}

## 과제
1. 반복 패턴 식별: 2개 이상의 팩트에서 공통으로 나타나는 구조적 패턴을 찾아라.
   (A3 레이어의 패턴 언어를 기준으로 클러스터링)
2. 메타 인사이트 도출: 각 클러스터에서 하나의 메타 인사이트를 서술하라.
   조건: 이 분야를 모르는 사람도 "보편적으로 참이다"라고 인정할 수 있어야 함.
3. 전략적 기회 영역: 패턴에서 UX 기획 관점의 기회 영역을 1-2문장으로 서술하라.

마크다운 금지. 아래 형식 그대로 출력하라.

[CLUSTER]
클러스터명: [패턴을 대표하는 이름]
포함팩트: [팩트 번호 목록, 예: 1, 3, 5]
공통패턴: [A3 레이어 기준 공통 구조 서술]
메타인사이트: [보편 원리]
기회영역: [UX 기획 관점 기회]
[/CLUSTER]

[OVERALL_INSIGHT]
전체 팩트 셋에서 도출되는 단 하나의 핵심 전략적 함의 (2-3문장)
[/OVERALL_INSIGHT]"""


def parse_synthesis(text: str) -> dict:
    """[CLUSTER]...[/CLUSTER] 블록과 [OVERALL_INSIGHT] 파싱"""
    clusters = []
    field_keys = ["클러스터명", "포함팩트", "공통패턴", "메타인사이트", "기회영역"]
    for block in re.findall(r"\[CLUSTER\](.*?)\[/CLUSTER\]", text, re.DOTALL):
        data = _parse_block(block.strip(), field_keys)
        if data.get("메타인사이트"):
            clusters.append(data)
    om = re.search(r"\[OVERALL_INSIGHT\](.*?)(?:\[/OVERALL_INSIGHT\]|\Z)", text, re.DOTALL)
    overall = om.group(1).strip() if om else ""
    return {"clusters": clusters, "overall_insight": overall}


async def _call_ollama(model: str, prompt: str, num_predict: int, num_ctx: int, timeout: int) -> str:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(OLLAMA_URL, json={
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.3, "num_predict": num_predict, "num_ctx": num_ctx},
        })
        resp.raise_for_status()
        return resp.json().get("response", "")


# ── 비스트리밍 엔드포인트 (레거시 유지) ─────────────────────────────────────
@router.post("/facts")
async def analyze_facts(body: AnalyzeRequest, db: Session = Depends(get_db)):
    q = db.query(Reference).filter(Reference.project_id == body.project_id)
    if body.ref_ids:
        q = q.filter(Reference.id.in_(body.ref_ids))
    else:
        q = q.filter(Reference.stage == body.stage, Reference.analyzed == 0)
    refs = q.all()

    if not refs:
        raise HTTPException(status_code=404, detail="분석할 레퍼런스가 없습니다")

    valid_refs = [r for r in refs if r.title and not any(
        kw in (r.content or "") for kw in ["서비스 접속이 원활하지 않", "잠시 후에 다시"]
    )]
    if not valid_refs:
        raise HTTPException(status_code=422, detail="유효한 내용이 있는 레퍼런스가 없습니다")

    try:
        raw_text = await _call_ollama(body.model, build_prompt(valid_refs), 1500, 8192, 600)
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Ollama 서버에 연결할 수 없습니다.")
    except httpx.ReadTimeout:
        raise HTTPException(status_code=504, detail="Ollama 응답 시간 초과")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"Ollama HTTP {e.response.status_code}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ollama 오류 ({type(e).__name__}): {str(e) or repr(e)}")

    facts = parse_facts(raw_text)
    if not facts:
        return {"facts": [], "raw": raw_text, "saved": 0}

    saved = []
    if body.auto_save:
        for f_data in facts:
            fact_id = str(uuid.uuid4())
            meta = json.dumps({
                "grade": f_data["grade"], "fact_type": f_data["fact_type"],
                "service": f_data["service"], "gates": f_data["gates"],
                "insight_grade": f_data.get("insight_grade", ""), "whys": f_data.get("whys", {}),
                "classification_reason": f_data.get("classification_reason", ""),
            }, ensure_ascii=False)
            stored_content = f"{f_data['content']}\n__META__{meta}"
            db.add(Fact(id=fact_id, project_id=body.project_id, content=stored_content, created_at=datetime.utcnow()))
            whys = f_data.get("whys", {})
            db.add(FiveWhys(
                id=str(uuid.uuid4()), project_id=body.project_id, fact_id=fact_id,
                fact_content=f_data["raw_fact"],
                why1=whys.get("Why1(서비스)", ""), why2=whys.get("Why2(산업)", ""),
                why3=whys.get("Why3(사용자)", ""), why4=whys.get("Why4(구조)", ""),
                why5=whys.get("Why5(확장)", ""), principle="", created_at=datetime.utcnow(),
            ))
            saved.append({"id": fact_id, "content": stored_content})
        for ref in valid_refs:
            ref.analyzed = 1
        db.commit()
    else:
        saved = facts

    return {"facts": saved, "raw": raw_text, "saved": len(saved), "analyzed_refs": len(valid_refs)}


# ── 2단계 스트리밍 엔드포인트 ────────────────────────────────────────────────
@router.post("/facts/stream")
async def analyze_facts_stream(body: AnalyzeRequest, db: Session = Depends(get_db)):
    q = db.query(Reference).filter(Reference.project_id == body.project_id)
    if body.ref_ids:
        q = q.filter(Reference.id.in_(body.ref_ids))
    else:
        q = q.filter(Reference.stage == body.stage, Reference.analyzed == 0)
    refs = q.all()

    valid_refs = [r for r in refs if r.title and not any(
        kw in (r.content or "") for kw in ["서비스 접속이 원활하지 않", "잠시 후에 다시"]
    )]

    def sse(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    async def generate():
        if not valid_refs:
            yield sse({"type": "error", "message": "분석할 유효한 레퍼런스가 없습니다"})
            return

        # ── Agent 1: 팩트 추출 (레퍼런스 병렬 처리) ─────────────────────────
        all_items: list[dict] = []
        analyzed_ref_ids: list[str] = []

        yield sse({"type": "stage1", "batch": 0, "total": len(valid_refs)})

        async def _extract_one(ref):
            try:
                raw1 = await _call_ollama(
                    FAST_MODEL, build_extraction_prompt([ref]),
                    num_predict=-1, num_ctx=8192, timeout=180,
                )
                ref_summary = parse_ref_summary(raw1)
                facts = parse_extracted_facts(raw1)
                print(f"[agent1 ref={ref.id[:8]}] {len(facts)}facts / {len(raw1)}chars", flush=True)
                for f in facts:
                    f["reference_id"] = ref.id
                    f["reference_summary"] = ref_summary
                    f["reference_content"] = (ref.content or "")[:1200].strip()
                return ref.id, facts
            except Exception as e:
                print(f"[agent1 ref={ref.id[:8]}] error: {e}", flush=True)
                return ref.id, []

        extract_results = await asyncio.gather(*[_extract_one(r) for r in valid_refs])
        for ref_id, facts in extract_results:
            analyzed_ref_ids.append(ref_id)
            for f in facts:
                all_items.append({"f_data": f, "why_data": None})

        yield sse({"type": "stage1", "batch": len(valid_refs), "total": len(valid_refs)})

        if not all_items:
            yield sse({"type": "done", "saved": 0})
            return

        # ── Agent 2: 컨텍스트 보강 (팩트별 병렬 Exa 검색) ───────────────────
        yield sse({"type": "enriching", "message": f"팩트 {len(all_items)}개 컨텍스트 수집 중..."})

        async def _enrich_one(item):
            f = item["f_data"]
            try:
                ctx = await enrich_fact_context(
                    service=f.get("service", ""),
                    fact_type=f.get("fact_type", ""),
                    fact_hint=f.get("raw_fact", "")[:80],
                )
                return ctx
            except Exception as e:
                print(f"[agent2] enrich error: {e}", flush=True)
                return ""

        enriched = await asyncio.gather(*[_enrich_one(item) for item in all_items])
        for item, ctx in zip(all_items, enriched):
            item["f_data"]["context_bundle"] = ctx

        gathered_count = sum(1 for c in enriched if c)
        yield sse({"type": "enriching", "message": f"컨텍스트 수집 완료 ({gathered_count}/{len(all_items)})"})

        # ── Agent 3: 5Why 심층 추론 — C등급 팩트는 원료 없음으로 스킵 ────────
        items_for_5why = [item for item in all_items if item["f_data"].get("grade", "") != "C"]
        items_c_grade  = [item for item in all_items if item["f_data"].get("grade", "") == "C"]
        if items_c_grade:
            print(f"[agent3] C등급 {len(items_c_grade)}개 5Why 스킵 (구조적 단서 없음)", flush=True)

        async def _reason_one(item, idx):
            f = item["f_data"]
            why_data = {"chain": [], "insight": "", "insight_grade": "", "whys": {}}
            for attempt in range(2):
                try:
                    raw2 = await _call_ollama(
                        DEFAULT_MODEL,
                        build_why_prompt(
                            f["raw_fact"], f["service"],
                            fact_type=f.get("fact_type", ""),
                            reference_summary=f.get("reference_summary", ""),
                            reference_content=f.get("reference_content", ""),
                            context_bundle=f.get("context_bundle", ""),
                        ),
                        num_predict=-1, num_ctx=32768, timeout=300,
                    )
                    why_data = parse_whys(raw2)
                    steps = len(why_data["chain"])
                    print(f"[agent3 fact={idx+1} attempt={attempt+1}] chain={steps}steps", flush=True)
                    if steps >= 1:
                        break
                    print(f"[agent3 fact={idx+1}] empty. preview: {raw2[:200]}", flush=True)
                except Exception as e:
                    print(f"[agent3 fact={idx+1} attempt={attempt+1}] error: {e}", flush=True)
            return idx, why_data

        tasks = {asyncio.ensure_future(_reason_one(item, i)): i for i, item in enumerate(items_for_5why)}
        done_count = 0
        for fut in asyncio.as_completed(list(tasks.keys())):
            idx, why_data = await fut
            items_for_5why[idx]["why_data"] = why_data
            done_count += 1
            yield sse({"type": "stage2", "fact": done_count, "total": len(items_for_5why)})

        # ── Agent 4: 크로스-팩트 합성 (팩트 2개 이상일 때) ───────────────────
        synthesis_result = None
        if len(all_items) >= 2:
            yield sse({"type": "stage3_start", "fact_count": len(all_items)})
            try:
                raw3 = await _call_ollama(
                    DEFAULT_MODEL, build_synthesis_prompt(all_items),
                    num_predict=-1, num_ctx=32768, timeout=300,
                )
                synthesis_result = parse_synthesis(raw3)
                print(f"[agent4] clusters={len(synthesis_result['clusters'])}", flush=True)
                yield sse({"type": "stage3_done",
                           "cluster_count": len(synthesis_result["clusters"])})
            except Exception as e:
                print(f"[agent4] error: {e}", flush=True)
                synthesis_result = None

        # ── 최종 저장: 추출+추론 완료 후 한 번에 DB 커밋 ───────────────────────
        saved = 0
        if body.auto_save:
            try:
                now = datetime.utcnow()
                for item in all_items:
                    f_data = item["f_data"]
                    why_data = item["why_data"] or {"chain": [], "insight": "", "insight_grade": "", "whys": {}}
                    chain = why_data.get("chain", [])
                    insight = why_data.get("insight", "")

                    fact_id = str(uuid.uuid4())
                    meta = json.dumps({
                        "grade": f_data["grade"], "fact_type": f_data["fact_type"],
                        "service": f_data["service"], "gates": f_data["gates"],
                        "insight_grade": why_data["insight_grade"],
                        "classification_reason": f_data.get("classification_reason", ""),
                        "reference_summary": f_data.get("reference_summary", ""),
                    }, ensure_ascii=False)
                    content = f"{f_data['content']}\n__META__{meta}"
                    db.add(Fact(id=fact_id, project_id=body.project_id,
                                reference_id=f_data.get("reference_id"),
                                content=content, created_at=now))
                    if chain:
                        db.add(FiveWhys(
                            id=str(uuid.uuid4()), project_id=body.project_id, fact_id=fact_id,
                            fact_content=f_data["raw_fact"],
                            why1=chain[0]["a"] if len(chain) > 0 else "",
                            why2=chain[1]["a"] if len(chain) > 1 else "",
                            why3=chain[2]["a"] if len(chain) > 2 else "",
                            why4=chain[3]["a"] if len(chain) > 3 else "",
                            why5=chain[4]["a"] if len(chain) > 4 else "",
                            chain_json=json.dumps(chain, ensure_ascii=False),
                            insight=insight, principle="", created_at=now,
                        ))
                    saved += 1

                if synthesis_result:
                    db.add(FactSynthesis(
                        id=str(uuid.uuid4()), project_id=body.project_id,
                        clusters_json=json.dumps(synthesis_result["clusters"], ensure_ascii=False),
                        overall_insight=synthesis_result.get("overall_insight", ""),
                        fact_count=len(all_items), created_at=now,
                    ))

                if analyzed_ref_ids:
                    db.query(Reference).filter(Reference.id.in_(analyzed_ref_ids)).update(
                        {"analyzed": 1}, synchronize_session=False
                    )
                db.commit()
                print(f"[save] {saved}facts committed", flush=True)
            except Exception as e:
                db.rollback()
                saved = 0
                print(f"[save] error: {str(e) or repr(e)}", flush=True)
                yield sse({"type": "error", "message": f"저장 실패: {str(e)}"})
                return

        yield sse({"type": "done", "saved": saved})

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/facts/{fact_id}/whys")
async def regenerate_whys(fact_id: str, db: Session = Depends(get_db)):
    """기존 팩트의 5Why를 재생성한다."""
    fact = db.query(Fact).filter(Fact.id == fact_id).first()
    if not fact:
        raise HTTPException(status_code=404, detail="팩트를 찾을 수 없습니다")

    META_SEP = "\n__META__"
    idx = fact.content.find(META_SEP)
    if idx == -1:
        raise HTTPException(status_code=422, detail="메타데이터가 없는 팩트입니다")

    try:
        meta = json.loads(fact.content[idx + len(META_SEP):])
    except Exception:
        raise HTTPException(status_code=422, detail="메타데이터 파싱 실패")

    raw_fact = fact.content[:idx].strip()
    # 팩트 텍스트에서 [등급 유형] [서비스] 접두사 제거
    raw_fact = re.sub(r"^\[.*?\]\s*", "", raw_fact).strip()
    service = meta.get("service", "")

    why_data = {"chain": [], "insight": "", "insight_grade": "", "whys": {}}
    for attempt in range(2):
        try:
            raw2 = await _call_ollama(DEFAULT_MODEL, build_why_prompt(raw_fact, service),
                                      num_predict=1000, num_ctx=3072, timeout=150)
            why_data = parse_whys(raw2)
            steps = len(why_data["chain"])
            print(f"[regen fact={fact_id} attempt={attempt+1}] chain={steps}steps", flush=True)
            if steps >= 1:
                break
            print(f"[regen fact={fact_id} attempt={attempt+1}] empty. preview: {raw2[:300]}", flush=True)
        except Exception as e:
            print(f"[regen fact={fact_id} attempt={attempt+1}] error: {str(e) or repr(e)}", flush=True)

    chain = why_data.get("chain", [])
    if not chain:
        raise HTTPException(status_code=500, detail="5Why 생성 실패 — Ollama 응답을 파싱할 수 없습니다. 백엔드 로그를 확인하세요.")

    insight = why_data.get("insight", "")

    # 메타 업데이트
    meta["insight_grade"] = why_data["insight_grade"]
    display_part = fact.content[:idx]
    fact.content = f"{display_part}{META_SEP}{json.dumps(meta, ensure_ascii=False)}"

    # five_whys 테이블 업데이트 또는 생성
    chain_json_str = json.dumps(chain, ensure_ascii=False)
    existing_fw = db.query(FiveWhys).filter(FiveWhys.fact_id == fact_id).first()
    if existing_fw:
        existing_fw.why1 = chain[0]["a"] if len(chain) > 0 else ""
        existing_fw.why2 = chain[1]["a"] if len(chain) > 1 else ""
        existing_fw.why3 = chain[2]["a"] if len(chain) > 2 else ""
        existing_fw.why4 = chain[3]["a"] if len(chain) > 3 else ""
        existing_fw.why5 = chain[4]["a"] if len(chain) > 4 else ""
        existing_fw.chain_json = chain_json_str
        existing_fw.insight = insight
    else:
        db.add(FiveWhys(
            id=str(uuid.uuid4()), project_id=fact.project_id, fact_id=fact_id,
            fact_content=raw_fact,
            why1=chain[0]["a"] if len(chain) > 0 else "",
            why2=chain[1]["a"] if len(chain) > 1 else "",
            why3=chain[2]["a"] if len(chain) > 2 else "",
            why4=chain[3]["a"] if len(chain) > 3 else "",
            why5=chain[4]["a"] if len(chain) > 4 else "",
            chain_json=chain_json_str, insight=insight,
            principle="", created_at=datetime.utcnow(),
        ))

    db.commit()
    return {"ok": True, "chain": chain, "insight": insight, "insight_grade": why_data["insight_grade"]}


@router.get("/models")
async def list_models():
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get("http://localhost:11434/api/tags")
            resp.raise_for_status()
            models = [m["name"] for m in resp.json().get("models", [])]
            return {"models": models, "status": "ok"}
    except Exception:
        return {"models": [], "status": "offline"}
