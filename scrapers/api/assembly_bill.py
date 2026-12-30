"""
국회 의안 동기화 모듈
=====================
Track A — 신규 법안 수집:
  1차 API에서 최신순으로 페이지를 받아, 페이지 전체가 DB에 존재하면 중단.
  신규 법안만 2·3차 API + AI 요약 후 DB 삽입. 발의자 의원코드는 bill_proposers에 함께 저장
  (실패한 법안은 backfill_bill_proposers.py가 이후 단계에서 보완).

Track B — 진행중 법안 상태 갱신:
  DB에서 미확정(status NOT IN 확정값) 법안 조회 → 3차 API로 상태만 갱신. AI 없음.
  소관위 상정 전 법안은 법안별로 배정된 요일(월~금)에 주 1회만 조회하고, 변경분은 일정 건수마다 바로 저장.
"""

import os
import sys
import zlib
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import count
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils.ai_client import call_openai, ASSEMBLY_BILL
from utils.supabase_client import (
    get_existing_bill_nos, get_pending_bills,
    save_bill, diff_bill_update, upsert_bill_updates,
    build_bill_proposer_rows, get_member_codes, save_bill_proposers,
)

BILL_LIST_URL    = "https://open.assembly.go.kr/portal/openapi/nzmimeepazxkubdpn"
BILL_SUMMARY_URL = "https://open.assembly.go.kr/portal/openapi/BPMBILLSUMMARY"
BILL_DETAIL_URL  = "https://open.assembly.go.kr/portal/openapi/BILLINFODETAIL"
SERVICE_KEY      = os.environ.get("ASSEMBLY_API_KEY", "")

# 국회 API 재시도 정책
#   - 연결 실패(ConnectTimeout 등): 1회만 재시도 — GitHub Actions(해외)에서 연결 자체가 안 되는 경우는
#     재시도해도 거의 성공하지 않아 대기 시간만 늘어남 (실패 1건당 최대 46초 → 10초)
#   - 응답 지연(read)·5xx/429: 기존대로 최대 3회, 지수 백오프
CONNECT_TIMEOUT = 5    # 서버와 연결을 맺기까지 기다리는 시간(초)
READ_TIMEOUT    = 10   # 연결 후 응답 데이터를 기다리는 시간(초)
_retry = Retry(
    total=3,
    connect=1,
    read=3,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"],
)
_session = requests.Session()
_session.mount("https://", HTTPAdapter(max_retries=_retry))


# ==============================================================================
# API 호출 함수
# ==============================================================================

def parse_xml(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
        return [
            {child.tag: (child.text or "").strip() for child in row}
            for row in root.findall("row")
        ]
    except ET.ParseError as e:
        print(f"[오류] XML 파싱 실패: {e}")
        return []


def fetch_bill_list(page: int, page_size: int) -> list[dict]:
    """1차 API: 22대 의안 목록 (최신순)."""
    try:
        response = _session.get(BILL_LIST_URL, params={
            "key": SERVICE_KEY, "type": "xml",
            "pIndex": page, "pSize": page_size, "age": 22,
        }, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        response.raise_for_status()
        return parse_xml(response.text)
    except requests.exceptions.HTTPError as e:
        print(f"[오류] HTTP 오류: {e} — {response.text[:200]}")
        return []
    except Exception as e:
        print(f"[오류] 의안 목록 요청 실패: {e}")
        return []


def fetch_bill_summary(bill_no: str) -> str:
    """2차 API: BILL_NO로 제안이유 및 주요내용 조회."""
    try:
        response = _session.get(BILL_SUMMARY_URL, params={
            "key": SERVICE_KEY, "type": "xml", "BILL_NO": bill_no,
        }, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        response.raise_for_status()
        rows = parse_xml(response.text)
        return rows[0].get("SUMMARY", "") if rows else ""
    except Exception as e:
        print(f"  [오류] 요약 조회 실패 (BILL_NO={bill_no}): {e}")
        return ""


def fetch_bill_detail(bill_id: str) -> dict:
    """3차 API: BILL_ID로 의안 상세정보 조회."""
    try:
        response = _session.get(BILL_DETAIL_URL, params={
            "key": SERVICE_KEY, "type": "xml", "BILL_ID": bill_id,
        }, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        response.raise_for_status()
        rows = parse_xml(response.text)
        return rows[0] if rows else {}
    except Exception as e:
        print(f"  [오류] 상세정보 조회 실패 (BILL_ID={bill_id}): {e}")
        return {}


# ==============================================================================
# Track A — 신규 법안 수집
# ==============================================================================

def sync_new_bills(page_size: int = 20) -> int:
    """
    1차 API를 최신순으로 순회하며 신규 법안만 삽입.
    한 페이지의 모든 법안이 DB에 존재하면 이후 페이지는 건너뜀.
    """
    if not SERVICE_KEY:
        print("[오류] ASSEMBLY_API_KEY가 설정되지 않았습니다.")
        return 0

    print("\n[Track A] 신규 법안 수집 시작")
    inserted = 0
    # 의원 정보 조회가 실패해도 법안 수집은 계속 진행 (발의자는 이번 실행에서만 건너뜀)
    try:
        member_codes: set[str] | None = get_member_codes()
    except Exception as e:
        print(f"  [경고] members 조회 실패 — 이번 실행은 발의자 저장을 건너뜀: {e}")
        member_codes = None
    missing_codes: set[str] = set()
    proposer_failed: list[str] = []

    for page in count(1):
        print(f"  [1차 API] 페이지 {page} 요청 중...")
        bills = fetch_bill_list(page, page_size)
        if not bills:
            print("  수신된 법안 없음, 중단.")
            break

        bill_nos  = [b.get("BILL_NO", "") for b in bills]
        existing  = get_existing_bill_nos(bill_nos)
        new_bills = [b for b in bills if b.get("BILL_NO", "") not in existing]
        print(f"  {len(bills)}건 수신 — 신규 {len(new_bills)}건 / 기존 {len(existing)}건")

        for i, bill in enumerate(new_bills, start=1):
            bill_no   = bill.get("BILL_NO", "")
            bill_id   = bill.get("BILL_ID", "")
            bill_name = bill.get("BILL_NAME", "")
            print(f"    [{i}/{len(new_bills)}] {bill_no} {bill_name[:30]}")

            summary    = fetch_bill_summary(bill_no)
            detail     = fetch_bill_detail(bill_id)
            ai_summary = call_openai(bill_name, summary, ASSEMBLY_BILL) if summary else None

            record = {
                "의안ID":        bill_id,
                "의안번호":       bill_no,
                "의안명":         bill_name,
                "소관위원회":     bill.get("COMMITTEE", ""),
                "제안일":         bill.get("PROPOSE_DT", ""),
                "대수":           bill.get("AGE", ""),
                "상세링크":       bill.get("DETAIL_LINK", ""),
                "발의자명단링크": bill.get("MEMBER_LIST", ""),
                "제안자":         bill.get("PROPOSER", ""),
                "대표발의자":     bill.get("RST_PROPOSER", ""),
                "공동발의자":     bill.get("PUBL_PROPOSER", ""),
                "주요내용":       summary,
                "AI요약":         ai_summary,
                "제안자구분":       detail.get("PPSR_KIND", ""),
                "소관위회부일":     detail.get("JRCMIT_CMMT_DT", ""),
                "소관위상정일":     detail.get("JRCMIT_PRSNT_DT", ""),
                "소관위처리일":     detail.get("JRCMIT_PROC_DT", ""),
                "소관위처리결과":   detail.get("JRCMIT_PROC_RSLT", ""),
                "법사위회부일":     detail.get("LAW_CMMT_DT", ""),
                "법사위체계처리일": detail.get("LAW_PRSNT_DT", ""),
                "법사위처리일":     detail.get("LAW_PROC_DT", ""),
                "법사위처리결과":   detail.get("LAW_PROC_RSLT", ""),
                "본회의상정일":     detail.get("RGS_PRSNT_DT", ""),
                "본회의의결일":     detail.get("RGS_RSLN_DT", ""),
                "본회의심의결과":   detail.get("RGS_CONF_RSLT", ""),
                "공포법률명":       detail.get("PROM_LAW_NM", ""),
                "공포일":           detail.get("PROM_DT", ""),
                "공포번호":         detail.get("PROM_NO", ""),
            }
            if save_bill(record):
                inserted += 1
                if member_codes is None:
                    proposer_failed.append(bill_no)
                    continue
                proposer_rows = build_bill_proposer_rows(
                    bill_id, bill.get("RST_MONA_CD", ""), bill.get("PUBL_MONA_CD", ""),
                )
                try:
                    _, missing = save_bill_proposers(proposer_rows, member_codes)
                    missing_codes |= missing
                except Exception as e:
                    print(f"    [경고] 발의자 저장 실패 ({bill_no}): {e}")
                    proposer_failed.append(bill_no)

        if not new_bills:
            print("  페이지 전체가 기존 법안 → 이후 페이지 건너뜀")
            break

    if proposer_failed:
        print(f"  [경고] 발의자를 저장하지 못한 법안 {len(proposer_failed)}건: {proposer_failed}")
    if missing_codes:
        print(f"  [경고] members에 없는 의원코드 {len(missing_codes)}개는 bill_proposers에서 제외: "
              f"{sorted(missing_codes)} — 해당 법안은 backfill_bill_proposers.py 단계에서 자동 보완")
    print(f"[Track A 완료] 신규 저장: {inserted}건")
    return inserted


# ==============================================================================
# Track B — 진행중 법안 상태 갱신
# ==============================================================================

PENDING_UPDATE_WORKERS = 4    # 국회 API 부하를 고려한 동시 요청 수 제한
PENDING_FLUSH_SIZE     = 200  # 변경분이 이만큼 모이면 바로 저장 — 중간에 작업이 끊겨도 저장된 만큼은 남음

# 소관위 상정 전 법안은 상태가 거의 바뀌지 않으므로 주 1회만 조회.
# 법안마다 월~금 중 하나의 요일을 고정 배정 → 매주 같은 요일에 조회되어 간격이 항상 7일.
# 요일은 UTC 기준: cron('0 22 * * 1-5')이 UTC 월~금에 돌기 때문 (KST로는 화~토 07:00).
# KST 요일을 쓰면 월요일 묶음이 영영 조회되지 않음.
# (UTC 주말에 수동 실행하면 상정 전 법안은 조회하지 않음)
ROTATION_DAYS = 5   # 월(0) ~ 금(4)


def is_low_activity(row: dict) -> bool:
    """소관위에 회부만 되고 아직 상정되지 않은 법안 (이후 단계 날짜가 하나도 없음)."""
    return bool(row.get("jrcmit_cmmt_dt")) and not any(
        row.get(k) for k in ("jrcmit_prsnt_dt", "jrcmit_proc_dt", "law_cmmt_dt",
                             "law_prsnt_dt", "law_proc_dt", "rgs_prsnt_dt", "rgs_rsln_dt")
    )


def is_due(row: dict, today: date) -> bool:
    """오늘 조회할 법안인지. 활동 중인 법안은 매일, 상정 전 법안은 bill_id별로 배정된 요일에만.
    hash()는 실행마다 값이 바뀌므로 crc32로 법안별 요일을 고정합니다."""
    if not is_low_activity(row):
        return True
    return zlib.crc32(row["bill_id"].encode()) % ROTATION_DAYS == today.weekday()


def update_pending_bills() -> int:
    """
    DB에서 미확정 법안을 꺼내 3차 API로 상태·위원회 등 필드를 갱신.
    AI 재실행 없음.

    조회(3차 API 호출 + 변경 여부 계산)는 ThreadPoolExecutor로 병렬 처리하고,
    실제로 값이 달라진 row는 PENDING_FLUSH_SIZE건마다 바로 upsert합니다.
    저장 실패가 있으면 나머지 조회·저장을 끝까지 진행한 뒤 예외를 발생시킵니다.
    """
    print("\n[Track B] 진행중 법안 갱신 시작")
    pending = get_pending_bills()
    today = datetime.now(timezone.utc).date()   # cron과 같은 UTC 기준 요일
    targets = [row for row in pending if is_due(row, today)]
    low = sum(1 for row in pending if is_low_activity(row))
    print(f"  진행중 법안: {len(pending)}건 (상정 전 {low}건은 요일별 주 1회) → 오늘 조회 {len(targets)}건")

    buffer: list[dict] = []
    updated = changed = failed_fetch = 0
    write_errors: list[str] = []

    def flush():
        nonlocal updated
        if not buffer:
            return
        try:
            updated += upsert_bill_updates(buffer)
        except Exception as e:
            write_errors.append(str(e))
        buffer.clear()

    done = 0
    with ThreadPoolExecutor(max_workers=PENDING_UPDATE_WORKERS) as pool:
        futures = {
            pool.submit(fetch_bill_detail, row["bill_id"]): row
            for row in targets
        }
        for future in as_completed(futures):
            row = futures[future]
            done += 1
            detail = future.result()
            if not detail:
                failed_fetch += 1
                continue
            changed_row = diff_bill_update(row["bill_id"], detail, row)
            if changed_row:
                changed += 1
                buffer.append(changed_row)
                if len(buffer) >= PENDING_FLUSH_SIZE:
                    flush()
            if done % 500 == 0:
                print(f"  [{done}/{len(targets)}] 조회 진행 — 변경 {changed}건 / 조회 실패 {failed_fetch}건")
    flush()

    print(f"[Track B 완료] 조회 {len(targets)}건 (실패 {failed_fetch}건) / 변경 감지 {changed}건 / 갱신 {updated}건")
    if write_errors:
        raise RuntimeError(f"Track B 저장 실패 {len(write_errors)}회: {write_errors[0]}")
    return updated


# ==============================================================================
# 진입점
# ==============================================================================

def sync_bills():
    sync_new_bills()
    update_pending_bills()


if __name__ == "__main__":
    sync_bills()
