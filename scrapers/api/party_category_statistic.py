"""
정당 × 카테고리 월별 통계 모듈
==============================
DB 함수 refresh_party_category_statistics()를 호출해 party_category_statistics를 전체 재계산합니다.
(bills · bill_proposers · member_party_history JOIN은 DB 안에서 수행 — 웹은 집계 테이블만 읽음)

실행 주기: 매일 1회, 법안·의원 동기화 이후
"""

import os
import sys
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils.supabase_client import _get_client


def run():
    print("[정당×카테고리 통계] 재계산 시작")
    result = _get_client().rpc("refresh_party_category_statistics").execute()
    print(f"[정당×카테고리 통계 완료] 저장: {result.data}행")


if __name__ == "__main__":
    run()
