"""
법안-발의자 보완 스크립트
=========================
발의자가 하나도 없는 법안(bills_without_proposers())만 골라, 1차 API에서 발의자 의원코드를 다시 받아
bill_proposers를 채웁니다.
  - 최초 실행: 모든 법안이 대상 → 기존 법안 전체 백필
  - 매일 실행: Track A에서 저장 실패·의원 미등록으로 빠진 법안만 보완 (대상이 없으면 API 호출 없이 종료)
이미 있는 (bill_id, mona_cd)는 건너뛰므로 여러 번 실행해도 안전합니다.

실행 순서: assembly_members.py → assembly_bill.py → backfill_bill_proposers.py
"""

import os
import sys
from itertools import count
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils.supabase_client import (
    _get_client, build_bill_proposer_rows, get_member_codes, save_bill_proposers,
)
from assembly_bill import fetch_bill_list

_PAGE_SIZE = 1000


def get_target_bills() -> tuple[set[str], str | None]:
    """발의자가 없는 법안의 bill_id 집합과 그중 가장 이른 propose_dt."""
    result = _get_client().rpc("bills_without_proposers").execute().data or {}
    return set(result.get("bill_ids") or []), result.get("min_propose_dt")


def backfill():
    targets, min_dt = get_target_bills()
    if not targets:
        print("[발의자 보완] 발의자가 없는 법안 없음")
        return
    print(f"[발의자 보완] 대상 {len(targets)}건 (제안일 {min_dt} 이후)")

    member_codes = get_member_codes()
    matched: set[str] = set()
    saved_total = 0
    missing_total: set[str] = set()

    for page in count(1):
        bills = fetch_bill_list(page, _PAGE_SIZE)
        if not bills:
            break

        # 페이지 단위로 바로 저장 — 대상이 많아도 메모리에 한 페이지 분량만 유지
        rows: list[dict] = []
        for b in bills:
            if b.get("BILL_ID") in targets:
                matched.add(b["BILL_ID"])
                rows += build_bill_proposer_rows(b["BILL_ID"], b.get("RST_MONA_CD", ""), b.get("PUBL_MONA_CD", ""))
        saved, missing = save_bill_proposers(rows, member_codes)
        saved_total += saved
        missing_total |= missing
        print(f"  [1차 API] 페이지 {page}: 매칭 누적 {len(matched)}/{len(targets)}건, 저장 {saved}행")

        # 1차 API는 제안일 최신순 — 대상을 모두 찾았거나 대상 중 가장 이른 제안일을 지나면 중단
        if len(matched) == len(targets) or (bills[-1].get("PROPOSE_DT") or "") < (min_dt or ""):
            break

    print(f"  발의자 저장 {saved_total}행")
    if len(matched) < len(targets):
        print(f"  [경고] API에서 찾지 못한 법안 {len(targets) - len(matched)}건: {sorted(targets - matched)[:20]}")
    if missing_total:
        print(f"  [경고] members에 없는 의원코드 {len(missing_total)}개 — 해당 법안은 다음 실행에서 다시 시도: "
              f"{sorted(missing_total)}")
    print("[발의자 보완 완료]")


if __name__ == "__main__":
    backfill()
