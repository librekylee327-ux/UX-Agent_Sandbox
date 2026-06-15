# Stage 1 — 목적 탐지 워크플로우

---

## 1. 레퍼런스 수집 경로

```mermaid
flowchart TD
    USER([사용자 인풋])

    USER -->|키워드 입력| KW["api/crawl/news · /smart"]
    USER -->|URL 직접 입력| URLNODE["api/crawl/url"]
    USER -->|수동 작성| MANUAL[직접 입력]

    %% 키워드 경로
    KW --> QE["gemma3:4b — 쿼리 다각화\nko 2개 + en 2개\n신규론칭 · 스타트업 · 차별화BM · 기술혁신"]
    QE -->|LLM 실패| QF["원본 키워드 단독 폴백 — 무중단"]
    QE -->|성공 4쿼리| EXA

    QF --> EXA["Exa API 병렬 실행\n쿼리별 × news + company\n최근 6개월 필터 — text 1500자 + summary"]
    EXA --> PLATUM["Platum RSS 병행\n한국 스타트업 전용 — 키워드 필터 2건"]
    PLATUM --> DEDUP["중복 URL 제거\npublished_at 내림차순 정렬"]

    %% URL 직접 입력 경로
    URLNODE --> PW["Playwright Chromium headless\ndomcontentloaded + 3초 대기 — timeout 30s"]
    PW -->|타임아웃 · 에러| PERR["error 반환 — 저장 안 됨"]
    PW -->|성공| BS["BeautifulSoup 파싱\narticle · main · div.content — 200자 초과 우선\nbody 폴백 — content max 5000자"]
    BS --> DEDUP

    MANUAL --> DEDUP

    DEDUP -->|이미 DB에 존재| SKIP["_skipped: true — 저장 안 됨"]
    DEDUP -->|신규| SAVE_REF[("References 저장\nanalyzed=0 · stage=1")]
```

---

## 2. AI 분석 파이프라인

```mermaid
flowchart TD
    BTN([AI 자동 추출 버튼 클릭\npendingRefs > 0\nOllama online])

    BTN --> QUERY[refs 쿼리\nref_ids 지정 → 해당 refs만\n미지정 → stage=1 AND analyzed=0]
    QUERY --> VALID[valid_refs 필터\ntitle 있음\n접속 오류 키워드 없음]

    VALID -->|valid_refs = 0| ERR_NOREFS[SSE error\n분석할 유효한\n레퍼런스가 없습니다]

    VALID -->|valid_refs ≥ 1| A1

    subgraph A1["AGENT 1 — 팩트 추출  gemma3:4b  SSE: stage1"]
        A1_PAR[valid_refs 전체\nasyncio.gather 병렬]
        A1_PAR --> A1_PROMPT[build_extraction_prompt\n레퍼런스 내용 → SUMMARY 추출\n3-Gate 판정]

        A1_PROMPT --> GATE{Gate 판정}
        GATE -->|Gate1+2+3| SA[등급 S/A]
        GATE -->|Gate2+3| B[등급 B]
        GATE -->|Gate1만| C[등급 C]
        GATE -->|미통과| NOISE[노이즈 → 출력 안 함]

        SA --> TYPEC[유형 분류\nTYPE A 행동 비관행\nTYPE B 구조 변화\nTYPE C 사용자 이상치\nTYPE D 수익·비용 이상]
        B --> TYPEC
        C --> TYPEC

        TYPEC --> PARSE[FACT 블록 파싱\n닫힘 태그 없어도 허용\n팩트 텍스트 5자 미만 스킵]
        A1_PROMPT -->|예외 발생| A1_FAIL[return ref_id, 빈 배열]
    end

    A1_FAIL --> COLLECT
    PARSE --> COLLECT[all_items 누적\nref_id·summary·content 1200자 첨부]

    COLLECT -->|all_items = 0| NOFACTS{auto_save?}
    NOFACTS -->|YES| DEL_REF[References DB 삭제]
    NOFACTS -->|NO| SSE_NF
    DEL_REF --> SSE_NF[SSE no_facts\nref_ids 포함]

    COLLECT -->|all_items ≥ 1| A2

    subgraph A2["AGENT 2 — 컨텍스트 보강  Exa API  SSE: enriching"]
        A2_PAR[전체 팩트\nasyncio.gather 병렬]
        A2_PAR --> A2_TYPE{팩트 TYPE}
        A2_TYPE -->|TYPE A| QA[전략·사례\nmarket differentiation]
        A2_TYPE -->|TYPE B| QB[시장구조\nindustry disruption]
        A2_TYPE -->|TYPE C| QC[사용자행동\nuser behavior]
        A2_TYPE -->|TYPE D| QD[수익모델\nmonetization]

        QA & QB & QC & QD --> EXA2[Exa news\n최근 1년\n관련 5건 → context_bundle]
        EXA2 -->|실패| EMPTY_CTX[빈 문자열\n분석 계속]
    end

    A2 --> A3

    subgraph A3["AGENT 3 — 5Why 추론  gemma3:12b  SSE: stage2  num_ctx 32768  timeout 300s"]
        A3_PAR[전체 팩트\nasyncio.ensure_future 병렬\n완료 순 SSE 방출]
        A3_PAR --> A3_PROMPT[build_why_prompt\n팩트 원문 + 서비스명\nfact_type\nreference_summary\nreference_content 1200자\ncontext_bundle Exa 5건]

        A3_PROMPT --> CHAIN[추상화 상승 체인\n단서 구조적 이격\nQ1·A1 서비스 구체\nQ2·A2 산업 이격\nQ3·A3 도메인 외부 도메인 용어 금지\nQ4·A4 인간·조직 역학\nQ5·A5 불변 원리\n핵심인사이트 A5 파생\n인사이트등급 S·A·B·C]

        CHAIN -->|chain steps ≥ 1| A3_OK[why_data 확정]
        CHAIN -->|chain = 0| RETRY{재시도\n최대 2회}
        RETRY -->|성공| A3_OK
        RETRY -->|2회 실패| A3_EMPTY[why_data 빈 상태\n분석 계속]
    end

    A3 --> A4

    subgraph A4["AGENT 4 — 크로스팩트 합성  gemma3:12b  SSE: stage3"]
        A4_CHECK{팩트 수}
        A4_CHECK -->|< 2개| SKIP_SYN[합성 스킵]
        A4_CHECK -->|≥ 2개| SYN[A3 레이어 기준 클러스터링\n공통패턴 → 메타인사이트 → 기회영역\nOVERALL_INSIGHT 전략적 함의]
        SYN -->|예외 발생| SYN_FAIL[synthesis_result = None\n분석 계속]
    end

    A4 --> SAVE

    subgraph SAVE["단일 DB 커밋  auto_save=True"]
        SAVE_F[Facts 저장\ncontent + __META__ json]
        SAVE_F -->|chain 있음| SAVE_FW[FiveWhys 저장\nchain_json · why1~5 · insight]
        SAVE_F -->|chain 없음| SAVE_FACT_ONLY[Fact만 저장]
        SAVE_FW & SAVE_FACT_ONLY --> SAVE_SYN{synthesis_result?}
        SAVE_SYN -->|있음| SAVE_FS[FactSynthesis 저장\nclusters_json · overall_insight]
        SAVE_SYN -->|없음| SAVE_REF2
        SAVE_FS --> SAVE_REF2[References.analyzed = 1]
        SAVE_REF2 --> COMMIT[DB commit]
        COMMIT -->|에러| ROLLBACK[rollback\nsaved=0\nSSE error 저장 실패]
    end

    COMMIT -->|성공| DONE[SSE done\nsaved: N]
```

---

## 3. 사용자 수동 액션 (분석 이후)

```mermaid
flowchart TD
    CARD([팩트 카드 렌더링])

    CARD -->|5Why 존재| SHOW_CHAIN[체인 표시\nQ1~Q5 · A1~A5\n핵심인사이트 · 인사이트등급]
    CARD -->|5Why 없음| NO_CHAIN[5Why 없음 상태 표시]

    NO_CHAIN --> REGEN
    SHOW_CHAIN --> REGEN

    REGEN([재생성 버튼])
    REGEN --> REGEN_API[POST /api/analyze/facts/id/whys\ngemma3:12b 재호출\nnum_ctx 3072\n최대 2회 재시도]
    REGEN_API -->|chain ≥ 1| REGEN_OK[editingChain 업데이트\nload 리프레시]
    REGEN_API -->|2회 실패| REGEN_FAIL[HTTP 500\n5Why 생성 실패 alert]

    EDIT([직접 편집 버튼])
    EDIT --> EDIT_FORM[chain_json · insight 수정]
    EDIT_FORM -->|id 있음| PUT_FW[PUT /api/five-whys/id]
    EDIT_FORM -->|id 없음 신규| POST_FW[POST /api/five-whys]

    DEL([삭제 버튼])
    DEL --> CONFIRM[confirm 모달]
    CONFIRM -->|팩트| DEL_F[DELETE /api/facts/id]
    CONFIRM -->|레퍼런스| DEL_R[DELETE /api/references/id]
    CONFIRM -->|5Why| DEL_FW[DELETE /api/five-whys/id]
```

---

## 4. 프론트엔드 상태 머신

```mermaid
stateDiagram-v2
    [*] --> Idle : 초기 마운트

    Idle --> Analyzing : 버튼 클릭\n(Ollama online + pendingRefs > 0)

    state Analyzing {
        [*] --> Stage1
        Stage1 : stage1 이벤트\n칩: 레퍼런스 N/M 팩트 추출 중...
        Stage1 --> Enriching : enriching 이벤트
        Enriching : enriching 이벤트\n칩: 5Whys 추론 준비 중...
        Enriching --> Stage2 : stage2 이벤트
        Stage2 : stage2 이벤트\n칩: 5Whys 추론 중 N/M...
        Stage2 --> Stage3 : stage3_start 이벤트
        Stage3 : stage3_start 이벤트\n칩: 메타 인사이트 합성 중...
    }

    Analyzing --> ResultOK : done 이벤트\nload() 리프레시
    Analyzing --> ResultNoFacts : no_facts 이벤트\nrefs 목록에서 해당 id 제거
    Analyzing --> ResultError : error 이벤트 또는 예외

    ResultOK : 초록 배너\n팩트 N개 자동 추출 완료 ✓
    ResultNoFacts : 황색 배너\n추출할만한 팩트가 없습니다\n레퍼런스가 삭제되었습니다
    ResultError : 빨간 배너\n오류: message

    ResultOK --> Idle : 배너 닫기
    ResultNoFacts --> Idle : 배너 닫기
    ResultError --> Idle : 배너 닫기
```

---

## 5. 데이터 흐름 요약

```mermaid
erDiagram
    References {
        string id
        string project_id
        int stage
        string title
        string url
        string content
        int analyzed
        datetime crawled_at
    }

    Facts {
        string id
        string project_id
        string reference_id
        string content
        datetime created_at
    }

    FiveWhys {
        string id
        string project_id
        string fact_id
        string fact_content
        string why1
        string why2
        string why3
        string why4
        string why5
        string chain_json
        string insight
        datetime created_at
    }

    FactSynthesis {
        string id
        string project_id
        string clusters_json
        string overall_insight
        int fact_count
        datetime created_at
    }

    References ||--o{ Facts : "reference_id (SET NULL on delete)"
    Facts ||--o| FiveWhys : "fact_id (CASCADE on delete)"
    Facts }o--|| FactSynthesis : "project_id 기준 N:1"
```

> **content 저장 포맷**
> ```
> [C등급 TYPE C] [서비스명] 팩트 본문 한 문장
> \n__META__{"grade":"C","fact_type":"TYPE C","service":"...","gates":"Gate1",
>             "insight_grade":"S","classification_reason":"...","reference_summary":"..."}
> ```
