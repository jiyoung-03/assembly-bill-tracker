-- =========================================================
-- 22대 국회의원 (현직 + 임기 중 그만둔 의원)
--   현직: nwvrqwxyaytdsfvhu (MONA_CD, POLY_NM = 현재 정당)
--   전직: ALLNAMEMBER (NAAS_CD = MONA_CD, PLPT_NM 마지막 값 = 22대 당선 당시 정당)
-- =========================================================
CREATE TABLE members (
    mona_cd        TEXT PRIMARY KEY,          -- 의원 고유코드
    name           TEXT NOT NULL,             -- HG_NM / NAAS_NM
    party          TEXT,                      -- 현재 정당 (전직은 elected_party와 동일, 위성정당명 그대로)
    elected_party  TEXT,                      -- 22대 당선 당시 정당 (ALLNAMEMBER PLPT_NM 마지막 값)
    is_current     BOOLEAN NOT NULL,          -- 현직 여부
    district       TEXT,                      -- 선거구 (동명이인 표시 구분용, 비례대표는 '비례대표')
    elect_type     TEXT,                      -- 지역구 / 비례대표
    reelection     TEXT,                      -- 초선 / 재선 ...
    committee      TEXT,                      -- 소속 위원회
    gender         TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- =========================================================
-- 법안-발의자 연결 (1차 API RST_MONA_CD / PUBL_MONA_CD)
-- =========================================================
CREATE TABLE bill_proposers (
    bill_id   TEXT NOT NULL REFERENCES bills(bill_id) ON DELETE CASCADE,
    mona_cd   TEXT NOT NULL REFERENCES members(mona_cd),
    role      TEXT NOT NULL CHECK (role IN ('rst', 'publ')),   -- rst: 대표발의, publ: 공동발의
    ord       SMALLINT NOT NULL,                                 -- API 명단 순서
    PRIMARY KEY (bill_id, mona_cd)
);

-- 의원별 대표/공동발의 법안 조회, 정당×카테고리 집계 JOIN
CREATE INDEX idx_bill_proposers_mona_cd_role
  ON bill_proposers(mona_cd, role);

-- 발의자가 하나도 없는 법안 (저장 실패·의원 미등록으로 빠진 법안) — backfill_bill_proposers.py가 매일 호출
-- 결과를 1행 JSON으로 반환: rpc 결과도 요청당 1000행 제한을 받으므로 행 단위로 돌려주지 않음
-- NOT EXISTS는 bill_proposers PK(bill_id, mona_cd) 인덱스로 처리
CREATE OR REPLACE FUNCTION bills_without_proposers()
RETURNS json
LANGUAGE sql
STABLE
AS $$
  SELECT json_build_object(
    'bill_ids',       COALESCE(json_agg(b.bill_id), '[]'::json),
    'min_propose_dt', MIN(b.propose_dt)
  )
  FROM bills b
  WHERE NOT EXISTS (SELECT 1 FROM bill_proposers bp WHERE bp.bill_id = b.bill_id);
$$;

-- =========================================================
-- 당적 이력
--   - 발의 당시 정당: propose_dt BETWEEN valid_from AND COALESCE(valid_to, '9999-12-31')
--   - source = 'manual': 직접 조사해 넣은 과거 이력 (2026-06-29 ~ 수집 시작 전)
--     source = 'api'   : assembly_members.py가 현직 API의 POLY_NM 변화를 감지해 기록
--   - 이력이 하나도 없는 의원은 동기화 시 22대 임기 시작일(2024-05-30)부터
--     현재 정당으로 1건 생성 → 직접 조사한 이력과 다르면 수동으로 수정
-- =========================================================
CREATE TABLE member_party_history (
    mona_cd     TEXT NOT NULL REFERENCES members(mona_cd),
    party       TEXT NOT NULL,
    valid_from  DATE NOT NULL,
    valid_to    DATE,                                            -- NULL이면 현재 정당
    source      TEXT NOT NULL CHECK (source IN ('manual', 'api')),
    note        TEXT,                                            -- 출처·근거 (예: 탈당 보도 링크)
    PRIMARY KEY (mona_cd, valid_from),
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

-- 같은 의원의 기간이 겹치지 않도록 보장 (발의 당시 정당이 2개로 잡히는 것 방지)
CREATE EXTENSION IF NOT EXISTS btree_gist;
ALTER TABLE member_party_history
  ADD CONSTRAINT member_party_history_no_overlap
  EXCLUDE USING gist (
    mona_cd WITH =,
    daterange(valid_from, COALESCE(valid_to, 'infinity'::date), '[]') WITH &&
  );

-- 의원당 현재 정당은 1건만
CREATE UNIQUE INDEX idx_member_party_history_current
  ON member_party_history(mona_cd) WHERE valid_to IS NULL;

-- =========================================================
-- RLS: 공개 정보이므로 anon 읽기 허용, 쓰기는 service_role만
-- =========================================================
ALTER TABLE members              ENABLE ROW LEVEL SECURITY;
ALTER TABLE bill_proposers       ENABLE ROW LEVEL SECURITY;
ALTER TABLE member_party_history ENABLE ROW LEVEL SECURITY;

CREATE POLICY "members_read"              ON members              FOR SELECT USING (true);
CREATE POLICY "bill_proposers_read"       ON bill_proposers       FOR SELECT USING (true);
CREATE POLICY "member_party_history_read" ON member_party_history FOR SELECT USING (true);

-- =========================================================
-- 정당 × 카테고리 월별 집계 (웹은 이 테이블만 읽음)
--   - party: 발의일(propose_dt) 기준 당적 (member_party_history), 이력이 없으면 '미확인'
--   - rst_bill_count:      그 정당 의원이 대표발의한 법안 수 (화면 기본값)
--   - involved_bill_count: 그 정당 의원이 대표 또는 공동발의로 참여한 법안 수
--                          (한 법안에 같은 당 의원이 여러 명이어도 1건)
--   - 월 단위로 저장 → 임의 기간은 SUM으로 합산 (한 법안은 한 달에만 속하므로 중복 없음)
-- =========================================================
CREATE TABLE party_category_statistics (
    ym                   CHAR(7) NOT NULL,                 -- '2026-07' (propose_dt 기준)
    party                TEXT    NOT NULL,
    category             TEXT    NOT NULL,                 -- NULL은 '미분류'
    rst_bill_count       INT4    NOT NULL,
    involved_bill_count  INT4    NOT NULL,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (ym, party, category)
);

ALTER TABLE party_category_statistics ENABLE ROW LEVEL SECURITY;
CREATE POLICY "party_category_statistics_read" ON party_category_statistics FOR SELECT USING (true);

-- 전체 재계산 (party_category_statistic.py가 매일 1회 rpc로 호출). 반환값: 저장된 행 수
CREATE OR REPLACE FUNCTION refresh_party_category_statistics()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  n integer;
BEGIN
  DELETE FROM party_category_statistics WHERE true;

  INSERT INTO party_category_statistics (ym, party, category, rst_bill_count, involved_bill_count)
  SELECT
    to_char(b.propose_dt, 'YYYY-MM'),
    COALESCE(h.party, '미확인'),
    COALESCE(b.category, '미분류'),
    COUNT(DISTINCT b.bill_id) FILTER (WHERE bp.role = 'rst'),
    COUNT(DISTINCT b.bill_id)
  FROM bills b
  JOIN bill_proposers bp ON bp.bill_id = b.bill_id
  LEFT JOIN member_party_history h
    ON h.mona_cd = bp.mona_cd
   AND b.propose_dt BETWEEN h.valid_from AND COALESCE(h.valid_to, '9999-12-31')
  WHERE b.propose_dt IS NOT NULL
  GROUP BY 1, 2, 3;

  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END;
$$;

-- SECURITY DEFINER이므로 anon/authenticated가 rpc로 호출하지 못하게 막음
REVOKE EXECUTE ON FUNCTION refresh_party_category_statistics() FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION refresh_party_category_statistics() TO service_role;

-- =========================================================
-- 의석 현황: assembly_seat 테이블 → members(현직) 기반 뷰로 대체
--   - 컬럼명·이름이 기존 테이블과 같아 웹(fetchAssemblySeats)은 수정 불필요
--   - 일반 뷰이므로 별도 갱신 없음: 조회 시점의 members로 계산 (현직 ~300행 GROUP BY)
--   - poly_group_nm: 20석 이상이면 교섭단체(정당명), 아니면 '비교섭단체' (국회법 제33조)
--     ※ 공동교섭단체는 이 규칙으로 표현되지 않음
--   - security_invoker: 조회자 권한으로 members RLS(anon 읽기 허용)를 그대로 적용
-- =========================================================
DROP TABLE IF EXISTS assembly_seat;

CREATE VIEW assembly_seat WITH (security_invoker = on) AS
WITH by_party AS (
  SELECT
    party                                            AS poly_nm,
    COUNT(*) FILTER (WHERE elect_type = '지역구')::int4  AS region,
    COUNT(*) FILTER (WHERE elect_type = '비례대표')::int4 AS representative,
    COUNT(*)::int4                                   AS sum
  FROM members
  WHERE is_current AND party IS NOT NULL
  GROUP BY party
), total AS (
  SELECT SUM(sum)::int4 AS sum FROM by_party
)
SELECT
  CASE WHEN p.sum >= 20 AND p.poly_nm <> '무소속' THEN p.poly_nm ELSE '비교섭단체' END AS poly_group_nm,
  p.poly_nm,
  p.region,
  p.representative,
  p.sum,
  ROUND(p.sum * 100.0 / NULLIF(t.sum, 0))::int4 AS per
FROM by_party p CROSS JOIN total t
UNION ALL
SELECT '합계', '합계',
       (SELECT SUM(region)::int4 FROM by_party),
       (SELECT SUM(representative)::int4 FROM by_party),
       t.sum, 100
FROM total t;
