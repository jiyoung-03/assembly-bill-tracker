"""
국회의원 동기화 모듈
====================
22대 국회의원(현직 + 임기 중 그만둔 의원)을 members 테이블에 upsert하고,
현재 정당이 바뀐 의원을 감지해 member_party_history에 기록합니다.

API:
  의석 현황  : nepjpxkkabqiqpbvk (정당별 의석 수 — 현직 명단 검증용, 저장하지 않음)
  현직 의원  : nwvrqwxyaytdsfvhu (MONA_CD, POLY_NM = 현재 정당)
  역대 의원  : ALLNAMEMBER       (NAAS_CD = MONA_CD, PLPT_NM = 대수별 당선 당시 정당 '/' 구분)

실행 흐름:
  1. 현직 명단의 정당별 인원이 의석 API와 다르면(일부만 수신 등) 아무것도 저장하지 않고 실패
  2. 현직 명단(코드 집합)이 DB와 같으면 ALLNAMEMBER(약 3,300명, 4페이지)는 호출하지 않고 현직만 갱신
     — 새 의원(승계·보궐)이나 그만둔 의원이 생긴 날에만 전체를 다시 구성
  3. 당적 이력 갱신 (아래 규칙)
  의석 현황 화면은 members 기반 뷰(assembly_seat)가 조회 시점에 계산합니다.

당적 이력 규칙 (member_party_history):
  - 이력이 없는 의원        → 22대 임기 시작일부터 현재 정당으로 1건 생성 (source='api')
  - 현재 정당 == 열린 이력  → 변경 없음
  - 현재 정당 != 열린 이력  → 열린 이력을 어제로 닫고, 오늘부터 새 이력 생성
  - 열린 이력이 없음(수동으로 모두 닫힘) → 마지막 valid_to 다음 날부터 새 이력 생성
  전직 의원은 정당 변화를 알 수 없으므로 이력이 없을 때 1건만 만들고 이후 건드리지 않습니다.
"""

import os
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils.supabase_client import _get_client, select_all

SEATS_URL           = "https://open.assembly.go.kr/portal/openapi/nepjpxkkabqiqpbvk"
CURRENT_MEMBERS_URL = "https://open.assembly.go.kr/portal/openapi/nwvrqwxyaytdsfvhu"
ALL_MEMBERS_URL     = "https://open.assembly.go.kr/portal/openapi/ALLNAMEMBER"
SERVICE_KEY         = os.environ.get("ASSEMBLY_API_KEY", "")

AGE_LABEL        = "제22대"
TERM_START_DATE  = "2024-05-30"   # 22대 국회 임기 시작일
_PAGE_SIZE       = 1000
KST              = ZoneInfo("Asia/Seoul")   # GitHub Actions 러너는 UTC — 당적 변경일은 한국 날짜 기준

# 국회 API 일시 오류 시 자동 재시도 (assembly_bill.py와 동일 정책)
_retry = Retry(
    total=3, connect=3, read=3, backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"],
)
_session = requests.Session()
_session.mount("https://", HTTPAdapter(max_retries=_retry))


# ==============================================================================
# API 호출
# ==============================================================================

def _fetch_all(url: str) -> list[dict]:
    """페이지를 끝까지 돌며 전체 row를 반환. API 오류 시 예외를 발생시킵니다."""
    rows: list[dict] = []
    page = 1
    while True:
        response = _session.get(url, params={
            "key": SERVICE_KEY, "type": "xml", "pIndex": page, "pSize": _PAGE_SIZE,
        }, timeout=30)
        response.raise_for_status()
        root = ET.fromstring(response.text)

        code = root.findtext("head/RESULT/CODE") or root.findtext("CODE", "")
        if code and code != "INFO-000":
            if code == "INFO-200" and rows:   # 해당하는 데이터 없음 = 마지막 페이지 다음
                return rows
            raise RuntimeError(f"API 오류 ({url}): {code} — {root.findtext('.//MESSAGE', '')}")

        batch = [
            {child.tag: (child.text or "").strip() for child in row}
            for row in root.findall("row")
        ]
        rows.extend(batch)
        if len(batch) < _PAGE_SIZE:
            return rows
        page += 1


def _last(value: str) -> str | None:
    """'미래통합당/국민의힘'처럼 대수별로 '/' 구분된 값에서 마지막(22대) 값."""
    parts = [p.strip() for p in (value or "").split("/") if p.strip()]
    return parts[-1] if parts else None


# ==============================================================================
# members
# ==============================================================================

def check_against_seats(current: dict[str, dict], seats: list[dict]) -> dict[str, tuple[int, int]]:
    """현직 명단의 정당별 인원과 의석 API를 비교해 다른 정당의 {정당: (명단 인원, 의석 수)}를 반환. 순수 함수."""
    listed: dict[str, int] = {}
    for m in current.values():
        party = m.get("POLY_NM") or ""
        listed[party] = listed.get(party, 0) + 1
    seat_counts = {
        s["POLY_NM"]: int(s.get("N3") or 0)
        for s in seats if s.get("POLY_NM") and s["POLY_NM"] != "합계"
    }
    return {
        p: (listed.get(p, 0), seat_counts.get(p, 0))
        for p in listed.keys() | seat_counts.keys()
        if listed.get(p, 0) != seat_counts.get(p, 0)
    }


def _current_row(mona_cd: str, cur: dict) -> dict:
    """현직 API 한 명 → members 행 (elected_party 제외: ALLNAMEMBER에서만 채움)."""
    return {
        "mona_cd":    mona_cd,
        "name":       cur["HG_NM"],
        "party":      cur.get("POLY_NM") or None,
        "is_current": True,
        "district":   cur.get("ORIG_NM") or None,
        "elect_type": cur.get("ELECT_GBN_NM") or None,
        "reelection": cur.get("REELE_GBN_NM") or None,
        "committee":  cur.get("CMITS") or cur.get("CMIT_NM") or None,
        "gender":     cur.get("SEX_GBN_NM") or None,
    }


def build_member_rows(current: dict[str, dict], all_22: dict[str, dict] | None,
                      known_parties: dict[str, str | None]) -> list[dict]:
    """members 행 목록을 만듭니다. 순수 함수.

    all_22가 None이면(현직 명단이 DB와 같은 날) 현직 의원 행만 만들고 elected_party는 보내지 않습니다
    → upsert가 보낸 컬럼만 갱신하므로 DB의 elected_party와 전직 의원 행은 그대로 유지됩니다.
    known_parties: DB에 이미 저장된 {mona_cd: party}. 현직 명단에서 빠진 의원은 이 값(마지막으로 알던 정당)을
    유지하고, 처음 보는 전직 의원만 당선 당시 정당을 씁니다.
    """
    if all_22 is None:
        return [_current_row(cd, cur) for cd, cur in current.items()]

    rows = []
    for mona_cd in current.keys() | all_22.keys():
        cur = current.get(mona_cd)
        hist = all_22.get(mona_cd, {})
        elected_party = _last(hist.get("PLPT_NM", ""))

        if cur:
            rows.append({**_current_row(mona_cd, cur), "elected_party": elected_party})
        else:
            # 임기 중 그만둔 의원: 현직일 때 기록한 마지막 정당을 유지, 처음 보는 경우만 당선 당시 정당(위성정당명 그대로)
            rows.append({
                "mona_cd":       mona_cd,
                "name":          hist["NAAS_NM"],
                "party":         known_parties.get(mona_cd) or elected_party,
                "elected_party": elected_party,
                "is_current":    False,
                "district":      _last(hist.get("ELECD_NM", "")),
                "elect_type":    _last(hist.get("ELECD_DIV_NM", "")),
                "reelection":    hist.get("RLCT_DIV_NM") or None,
                "committee":     hist.get("BLNG_CMIT_NM") or None,
                "gender":        hist.get("NTR_DIV") or None,
            })
    return rows


def upsert_members(rows: list[dict]) -> int:
    now = datetime.now(timezone.utc).isoformat()
    result = (
        _get_client()
        .table("members")
        .upsert([{**r, "updated_at": now} for r in rows], on_conflict="mona_cd")
        .execute()
    )
    return len(result.data or [])


# ==============================================================================
# member_party_history
# ==============================================================================

def plan_party_history(members: list[dict], history: list[dict], today: date) -> tuple[list[dict], list[dict], list[dict]]:
    """현재 members 상태와 기존 이력을 비교해 (insert, close, rename) 목록을 반환. DB I/O 없음.

    close : 열린 이력을 닫을 {mona_cd, valid_from, valid_to}
    rename: 오늘 시작한 열린 이력의 정당만 바꿀 {mona_cd, valid_from, party} (같은 날 두 번 바뀐 경우)
    """
    by_member: dict[str, list[dict]] = {}
    for h in history:
        by_member.setdefault(h["mona_cd"], []).append(h)

    inserts, closes, renames = [], [], []
    today_s = today.isoformat()
    for m in members:
        party = m["party"]
        if not party:
            continue
        rows = by_member.get(m["mona_cd"], [])

        if not rows:
            inserts.append({"mona_cd": m["mona_cd"], "party": party,
                            "valid_from": TERM_START_DATE, "valid_to": None, "source": "api"})
            continue
        if not m["is_current"]:
            continue

        open_row = next((h for h in rows if h["valid_to"] is None), None)
        if open_row is None:
            last_to = max(date.fromisoformat(h["valid_to"]) for h in rows)
            inserts.append({"mona_cd": m["mona_cd"], "party": party,
                            "valid_from": (last_to + timedelta(days=1)).isoformat(),
                            "valid_to": None, "source": "api"})
        elif open_row["party"] != party:
            if open_row["valid_from"] >= today_s:
                renames.append({"mona_cd": m["mona_cd"], "valid_from": open_row["valid_from"], "party": party})
            else:
                closes.append({"mona_cd": m["mona_cd"], "valid_from": open_row["valid_from"],
                               "valid_to": (today - timedelta(days=1)).isoformat()})
                inserts.append({"mona_cd": m["mona_cd"], "party": party,
                                "valid_from": today_s, "valid_to": None, "source": "api"})
                print(f"    [당적 변경] {m['name']}: {open_row['party']} → {party}")
    return inserts, closes, renames


def sync_party_history(members: list[dict]) -> int:
    client = _get_client()
    history = select_all("member_party_history", "mona_cd,valid_from,party,valid_to", "mona_cd,valid_from")

    inserts, closes, renames = plan_party_history(members, history, datetime.now(KST).date())

    # 닫기를 먼저 해야 같은 의원의 새 이력이 기간 겹침 제약에 걸리지 않음
    for c in closes:
        client.table("member_party_history").update({"valid_to": c["valid_to"]}) \
            .eq("mona_cd", c["mona_cd"]).eq("valid_from", c["valid_from"]).execute()
    for r in renames:
        client.table("member_party_history").update({"party": r["party"]}) \
            .eq("mona_cd", r["mona_cd"]).eq("valid_from", r["valid_from"]).execute()
    if inserts:
        client.table("member_party_history").insert(inserts).execute()

    print(f"  [당적 이력] 신규 {len(inserts)}건 / 종료 {len(closes)}건 / 정정 {len(renames)}건")
    return len(inserts) + len(closes) + len(renames)


# ==============================================================================
# 진입점
# ==============================================================================

def sync_members():
    if not SERVICE_KEY:
        raise RuntimeError("ASSEMBLY_API_KEY가 설정되지 않았습니다.")

    print("\n[의원 동기화] 시작")
    current = {m["MONA_CD"]: m for m in _fetch_all(CURRENT_MEMBERS_URL) if m.get("MONA_CD")}
    mismatch = check_against_seats(current, _fetch_all(SEATS_URL))
    if mismatch:
        detail = ", ".join(f"{p} 명단 {a}명/의석 {b}석" for p, (a, b) in sorted(mismatch.items()))
        raise RuntimeError(f"현직 명단({len(current)}명)이 의석 현황과 달라 갱신하지 않음: {detail}")
    print(f"  [API] 현직 {len(current)}명 — 의석 현황과 정당별 인원 일치")

    db_members = select_all("members", "mona_cd,party,is_current", "mona_cd")
    known_parties = {m["mona_cd"]: m["party"] for m in db_members}
    db_current = {m["mona_cd"] for m in db_members if m["is_current"]}

    if db_current == current.keys():
        all_22 = None
        print("  현직 명단 변동 없음 — 현직 의원만 갱신")
    else:
        all_22 = {
            m["NAAS_CD"]: m for m in _fetch_all(ALL_MEMBERS_URL)
            if AGE_LABEL in m.get("GTELT_ERACO", "") and m.get("NAAS_CD")
        }
        print(f"  현직 명단 변동: 추가 {len(current.keys() - db_current)}명 / 제외 {len(db_current - current.keys())}명"
              f" — 22대 전체 {len(all_22)}명으로 재구성")

    rows = build_member_rows(current, all_22, known_parties)
    saved = upsert_members(rows)
    print(f"  [Supabase] members 저장: {saved}건")
    sync_party_history(rows)
    print("[의원 동기화 완료]")


if __name__ == "__main__":
    sync_members()
