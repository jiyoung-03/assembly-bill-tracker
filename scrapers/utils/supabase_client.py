"""
Supabase 연동 모듈
=================
articles 테이블에 크롤링된 기사를 저장합니다.
origin_url UNIQUE 제약조건 기반 upsert로 중복을 처리합니다.

사전 조건 (Supabase SQL Editor에서 1회 실행):
  ALTER TABLE public.articles
  ADD CONSTRAINT articles_origin_url_unique UNIQUE (origin_url);
"""

import os
from itertools import count
from supabase import create_client, Client
from dotenv import load_dotenv

from utils.ai_client import validate_category

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

_client: Client | None = None


def _get_client() -> Client:
    global _client
    if _client is None:
        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL 또는 SUPABASE_KEY 환경변수가 설정되지 않았습니다.")
        _client = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _client


def get_existing_urls(urls: list[str]) -> set[str]:
    """
    URL 목록 중 이미 DB에 존재하는 origin_url 집합을 반환합니다.
    PostgREST GET 요청의 URL 길이 제한(약 8KB)을 피하기 위해
    100개씩 청크로 나눠 조회한 뒤 합칩니다.
    """
    if not urls:
        return set()

    CHUNK_SIZE = 100
    existing: set[str] = set()

    try:
        client = _get_client()
        for i in range(0, len(urls), CHUNK_SIZE):
            chunk = urls[i:i + CHUNK_SIZE]
            result = (
                client
                .table("articles")
                .select("origin_url")
                .in_("origin_url", chunk)
                .execute()
            )
            existing.update(row["origin_url"] for row in (result.data or []))
    except Exception as e:
        print(f"  [Supabase] 기존 URL 조회 오류: {e}")

    return existing


def save_article(article: dict) -> bool:
    """
    article 딕셔너리를 articles 테이블에 upsert합니다.
    origin_url이 이미 존재하면 조용히 건너뜁니다.

    article 딕셔너리 필수 키:
      - url          → origin_url
      - title        → title
      - summary      → summary         (list[str], 4개 문장 배열)
      - keywords     → keywords        (list[str], 맥락 키워드 배열)
      - media_name   → publisher
      - published_at → published_at    (ISO 8601 문자열, 없으면 현재 UTC 시각 사용)
    """
    published_at = article.get("published_at")
    if not published_at:
        print(f"  [건너뜀] published_at 없음: {article.get('url', '')[:60]}")
        return False

    data = {
        "title": article["title"],
        "summary": article["summary"],
        "publisher": article["media_name"],
        "published_at": published_at,
        "origin_url": article["url"],
        "category": article["category"],
        "isforeign": article["isforeign"],
        "keywords": article.get("keywords", []),
        "reporter": article.get("reporter"),
    }

    try:
        result = (
            _get_client()
            .table("articles")
            .upsert(data, on_conflict="origin_url", ignore_duplicates=True)
            .execute()
        )
        if result.data:
            print(f"  [Supabase] 저장 완료: {article['title'][:40]}...")
            return True
        print(f"  [Supabase] 중복 기사 건너뜀: {article['url'][:60]}...")
        return False
    except Exception as e:
        print(f"  [Supabase] 저장 오류: {e}")
        return False


# ==============================================================================
# 국회 의안 (bills 테이블)
# ==============================================================================

FINAL_BILL_STATUSES = {"가결", "부결", "철회", "공포", "폐기"}


def _to_date(s: str) -> str | None:
    """날짜 문자열을 'YYYY-MM-DD'로 정규화. 빈 값이면 None 반환.
    - 'YYYYMMDD'   (8자리 숫자) → 'YYYY-MM-DD'
    - 'YYYY-MM-DD' (이미 ISO)  → 그대로 반환
    """
    s = (s or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    return None


def _derive_bill_status(bill: dict) -> str:
    """처리 결과 정규화."""
    if bill.get("공포일"):
        return "공포"
    rgs = bill.get("본회의심의결과", "")
    if "가결" in rgs:
        return "가결"
    if "부결" in rgs:
        return "부결"
    if "철회" in rgs:
        return "철회"
    for field in ("소관위처리결과", "법사위처리결과"):
        r = bill.get(field, "")
        if "철회" in r:
            return "철회"
        if "폐기" in r:
            return "폐기"
    return "진행중"


def get_existing_bill_nos(bill_nos: list[str]) -> set[str]:
    """bill_nos 중 이미 DB에 존재하는 bill_no 집합 반환."""
    if not bill_nos:
        return set()
    try:
        result = (
            _get_client()
            .table("bills")
            .select("bill_no")
            .in_("bill_no", bill_nos)
            .execute()
        )
        return {row["bill_no"] for row in (result.data or [])}
    except Exception as e:
        print(f"  [Supabase] 의안 조회 오류: {e}")
        return set()


# _derive_update_fields()가 갱신하는 컬럼 + upsert에 필요한 NOT NULL 컬럼(bill_no, bill_name)
_PENDING_BILL_COLUMNS = (
    "bill_id,bill_no,bill_name,status,committee,"
    "jrcmit_cmmt_dt,jrcmit_prsnt_dt,jrcmit_proc_dt,jrcmit_proc_rslt,"
    "law_cmmt_dt,law_prsnt_dt,law_proc_dt,law_proc_rslt,"
    "rgs_prsnt_dt,rgs_rsln_dt,rgs_conf_rslt,"
    "prom_law_nm,prom_dt,prom_no"
)


_PAGE_SIZE = 1000


def get_pending_bills() -> list[dict]:
    """status가 확정되지 않은 법안 목록 반환 (변경 여부 비교를 위해 갱신 대상 컬럼 전체 포함).
    Supabase는 요청당 최대 1000행만 반환하므로 range로 끝까지 페이지 단위 조회합니다.
    """
    rows: list[dict] = []
    try:
        for start in count(0, _PAGE_SIZE):
            page = (
                _get_client()
                .table("bills")
                .select(_PENDING_BILL_COLUMNS)
                .not_.in_("status", list(FINAL_BILL_STATUSES))
                .order("bill_id")
                .range(start, start + _PAGE_SIZE - 1)
                .execute()
            ).data or []
            rows.extend(page)
            if len(page) < _PAGE_SIZE:
                return rows
    except Exception as e:
        print(f"  [Supabase] 진행중 의안 조회 오류: {e}")
        return []


def save_bill(bill: dict) -> bool:
    """신규 법안을 bills 테이블에 삽입합니다."""
    ai = bill.get("AI요약") or {}
    age_raw = bill.get("대수", "")
    data = {
        "bill_id":          bill["의안ID"],
        "bill_no":          bill["의안번호"],
        "bill_name":        bill["의안명"],
        "committee":        bill.get("소관위원회") or None,
        "propose_dt":       _to_date(bill.get("제안일", "")),
        "age":              int(age_raw) if age_raw and age_raw.isdigit() else None,
        "detail_link":      bill.get("상세링크") or None,
        "member_list":      bill.get("발의자명단링크") or None,
        "proposer":         bill.get("제안자") or None,
        "rst_proposer":     bill.get("대표발의자") or None,
        "publ_proposer":    bill.get("공동발의자") or None,
        "summary":          bill.get("주요내용") or None,
        "ppsr_kind":        bill.get("제안자구분") or None,
        "jrcmit_cmmt_dt":   _to_date(bill.get("소관위회부일", "")),
        "jrcmit_prsnt_dt":  _to_date(bill.get("소관위상정일", "")),
        "jrcmit_proc_dt":   _to_date(bill.get("소관위처리일", "")),
        "jrcmit_proc_rslt": bill.get("소관위처리결과") or None,
        "law_cmmt_dt":      _to_date(bill.get("법사위회부일", "")),
        "law_prsnt_dt":     _to_date(bill.get("법사위체계처리일", "")),
        "law_proc_dt":      _to_date(bill.get("법사위처리일", "")),
        "law_proc_rslt":    bill.get("법사위처리결과") or None,
        "rgs_prsnt_dt":     _to_date(bill.get("본회의상정일", "")),
        "rgs_rsln_dt":      _to_date(bill.get("본회의의결일", "")),
        "rgs_conf_rslt":    bill.get("본회의심의결과") or None,
        "prom_law_nm":      bill.get("공포법률명") or None,
        "prom_dt":          _to_date(bill.get("공포일", "")),
        "prom_no":          bill.get("공포번호") or None,
        "status":           _derive_bill_status(bill),
        "ai_reason":        ai.get("reason") or None,
        "ai_content":       ai.get("summary") or None,
        "ai_benefit":       ai.get("benefit") or None,
        "ai_consideration": ai.get("consideration") or None,
        "category":         validate_category(ai.get("category")),
    }
    try:
        result = _get_client().table("bills").insert(data).execute()
        if result.data:
            print(f"  [Supabase] 의안 저장: {bill['의안명'][:40]}")
            return True
        return False
    except Exception as e:
        print(f"  [Supabase] 의안 저장 오류: {e}")
        return False


# ==============================================================================
# 법안-발의자 연결 (bill_proposers 테이블)
# ==============================================================================

def build_bill_proposer_rows(bill_id: str, rst_mona_cd: str, publ_mona_cd: str) -> list[dict]:
    """1차 API의 RST_MONA_CD / PUBL_MONA_CD(쉼표 구분)를 bill_proposers 행으로 변환. 순수 함수.
    API 명단 순서를 ord로 보존하고, 대표발의자와 공동발의자에 같은 코드가 있으면 대표발의로 1번만 넣습니다.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    for role, raw in (("rst", rst_mona_cd), ("publ", publ_mona_cd)):
        for ord_, code in enumerate(c.strip() for c in (raw or "").split(",")):
            if code and code not in seen:
                seen.add(code)
                rows.append({"bill_id": bill_id, "mona_cd": code, "role": role, "ord": ord_})
    return rows


def select_all(table: str, columns: str, order: str) -> list[dict]:
    """테이블 전체를 페이지 단위로 끝까지 조회. Supabase는 .limit() 값과 무관하게 요청당 최대 1000행만
    반환하므로 전체가 필요한 조회는 반드시 이 함수를 씁니다. order는 페이지 경계가 흔들리지 않도록
    유일한 컬럼(PK)을 지정합니다. 오류 시 예외를 그대로 올립니다."""
    rows: list[dict] = []
    client = _get_client()
    for start in count(0, _PAGE_SIZE):
        page = (
            client.table(table).select(columns).order(order)
            .range(start, start + _PAGE_SIZE - 1).execute()
        ).data or []
        rows.extend(page)
        if len(page) < _PAGE_SIZE:
            return rows


def get_member_codes() -> set[str]:
    """members 테이블의 mona_cd 전체 집합."""
    return {row["mona_cd"] for row in select_all("members", "mona_cd", "mona_cd")}


def save_bill_proposers(rows: list[dict], member_codes: set[str]) -> tuple[int, set[str]]:
    """bill_proposers에 삽입(이미 있으면 건너뜀). (저장 건수, members에 없는 코드 집합)을 반환합니다.

    법안 단위로 전부 아니면 전무: 발의자 중 하나라도 members에 없으면 그 법안의 발의자는 하나도 넣지 않습니다.
    일부만 들어가면 "발의자가 없는 법안"으로 잡히지 않아 영영 보완되지 않기 때문입니다.
    빠진 법안은 매일 backfill_bill_proposers.py가 bills_without_proposers()로 찾아 다시 채웁니다.
    """
    missing = {r["mona_cd"] for r in rows if r["mona_cd"] not in member_codes}
    skipped_bills = {r["bill_id"] for r in rows if r["mona_cd"] in missing}
    valid = [r for r in rows if r["bill_id"] not in skipped_bills]
    saved = 0
    client = _get_client()
    for i in range(0, len(valid), _UPSERT_CHUNK_SIZE):
        chunk = valid[i:i + _UPSERT_CHUNK_SIZE]
        result = (
            client.table("bill_proposers")
            .upsert(chunk, on_conflict="bill_id,mona_cd", ignore_duplicates=True)
            .execute()
        )
        saved += len(result.data or [])
    return saved, missing


def get_bills_without_category() -> list[dict]:
    """category가 NULL인 bills 목록(bill_id, bill_name, summary) 반환."""
    try:
        result = (
            _get_client()
            .table("bills")
            .select("bill_id,bill_name,summary")
            .is_("category", "null")
            .not_.is_("summary", "null")
            .execute()
        )
        return result.data or []
    except Exception as e:
        print(f"  [Supabase] 카테고리 없는 의안 조회 오류: {e}")
        return []


def update_bill_category(bill_id: str, category: str) -> bool:
    """bill_id에 해당하는 법안의 category 필드만 갱신."""
    try:
        result = (
            _get_client()
            .table("bills")
            .update({"category": category})
            .eq("bill_id", bill_id)
            .execute()
        )
        if result.data:
            print(f"  [Supabase] 카테고리 갱신: {bill_id} → {category}")
            return True
        return False
    except Exception as e:
        print(f"  [Supabase] 카테고리 갱신 오류 ({bill_id}): {e}")
        return False


def _derive_update_fields(detail: dict) -> dict:
    """3차 API 결과를 DB 컬럼 형태로 변환. 순수 함수 — DB I/O 없음."""
    bill_for_status = {
        "공포일":         detail.get("PROM_DT", ""),
        "본회의심의결과": detail.get("RGS_CONF_RSLT", ""),
        "소관위처리결과": detail.get("JRCMIT_PROC_RSLT", ""),
        "법사위처리결과": detail.get("LAW_PROC_RSLT", ""),
    }
    return {
        "committee":        detail.get("JRCMIT_NM") or None,
        "jrcmit_cmmt_dt":   _to_date(detail.get("JRCMIT_CMMT_DT", "")),
        "jrcmit_prsnt_dt":  _to_date(detail.get("JRCMIT_PRSNT_DT", "")),
        "jrcmit_proc_dt":   _to_date(detail.get("JRCMIT_PROC_DT", "")),
        "jrcmit_proc_rslt": detail.get("JRCMIT_PROC_RSLT") or None,
        "law_cmmt_dt":      _to_date(detail.get("LAW_CMMT_DT", "")),
        "law_prsnt_dt":     _to_date(detail.get("LAW_PRSNT_DT", "")),
        "law_proc_dt":      _to_date(detail.get("LAW_PROC_DT", "")),
        "law_proc_rslt":    detail.get("LAW_PROC_RSLT") or None,
        "rgs_prsnt_dt":     _to_date(detail.get("RGS_PRSNT_DT", "")),
        "rgs_rsln_dt":      _to_date(detail.get("RGS_RSLN_DT", "")),
        "rgs_conf_rslt":    detail.get("RGS_CONF_RSLT") or None,
        "prom_law_nm":      detail.get("PROM_LAW_NM") or None,
        "prom_dt":          _to_date(detail.get("PROM_DT", "")),
        "prom_no":          detail.get("PROM_NO") or None,
        "status":           _derive_bill_status(bill_for_status),
    }


def diff_bill_update(bill_id: str, detail: dict, existing: dict) -> dict | None:
    """existing(get_pending_bills로 조회한 현재 DB 값)과 비교해 달라진 필드가
    있으면 bill_id를 포함한 전체 row dict를, 없으면 None을 반환합니다.
    DB I/O 없음 — ThreadPoolExecutor 등에서 병렬로 호출해도 안전합니다.

    bill_no/bill_name은 값이 바뀌지 않지만 반드시 포함해야 합니다. upsert(INSERT ... ON CONFLICT)는
    충돌 여부와 관계없이 NOT NULL 제약을 먼저 검사하므로, 빠지면 모든 갱신이 23502 오류로 실패합니다.
    """
    data = _derive_update_fields(detail)
    if all(existing.get(k) == v for k, v in data.items()):
        return None
    return {
        "bill_id":   bill_id,
        "bill_no":   existing["bill_no"],
        "bill_name": existing["bill_name"],
        **data,
    }


_UPSERT_CHUNK_SIZE = 500


def upsert_bill_updates(rows: list[dict]) -> int:
    """변경된 row들을 청크 단위로 묶어 upsert. 성공적으로 반영된 row 수 반환.
    한 청크라도 실패하면 나머지 청크까지 시도한 뒤 RuntimeError를 발생시켜 워크플로를 실패 처리합니다.
    """
    if not rows:
        return 0

    total = 0
    failed = 0
    client = _get_client()
    for i in range(0, len(rows), _UPSERT_CHUNK_SIZE):
        chunk = rows[i:i + _UPSERT_CHUNK_SIZE]
        try:
            result = client.table("bills").upsert(chunk, on_conflict="bill_id").execute()
            n = len(result.data or [])
            total += n
            print(f"  [Supabase] 갱신 완료: {n}건 (청크 {i // _UPSERT_CHUNK_SIZE + 1})")
        except Exception as e:
            failed += len(chunk)
            print(f"  [Supabase] 갱신 오류 (청크 {i // _UPSERT_CHUNK_SIZE + 1}): {e}")
    if failed:
        raise RuntimeError(f"의안 갱신 실패: {failed}건 (성공 {total}건)")
    return total
