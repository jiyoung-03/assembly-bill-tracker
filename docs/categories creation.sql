-- bills / bills_weekly_statistics의 category 컬럼이 자유 텍스트라 오타·목록 불일치가
-- DB 에러 없이 조용히 발생할 수 있는 문제를 categories 테이블 + FK로 차단한다.
--
-- 값 목록은 프론트엔드 BILL_CATEGORIES(17개) 기준이 아니라, 실제 운영 데이터에
-- 존재하는 category 값 전체(23개, bills + bills_weekly_statistics 합집합)로 채운다.
-- (AI 분류 프롬프트가 시간에 따라 관광/농업/세금/소비자 보호/안전/통신까지
--  출력해왔기 때문 — 이 6개가 빠진 채로 시드하면 기존 row에서 FK 위반 발생)

CREATE TABLE categories (
  name TEXT PRIMARY KEY
);

INSERT INTO categories (name) VALUES
  ('경제'), ('노동'), ('교육'), ('복지'), ('환경'),
  ('국방'), ('안전'), ('외교'),
  ('산업'), ('농업'), ('과학기술'), ('교통'), ('통신'),
  ('금융'), ('세금'), ('소비자 보호'), ('부동산'),
  ('의료'), ('문화'), ('관광'),
  ('행정'), ('사법'),
  ('미분류');

-- category가 NULL인 row(AI 분류 전)는 FK 제약에서 자동으로 허용됨 (NULL은 검사 대상 아님)
ALTER TABLE bills
  ADD CONSTRAINT fk_bills_category
  FOREIGN KEY (category) REFERENCES categories(name);

ALTER TABLE bills_weekly_statistics
  ADD CONSTRAINT fk_bills_weekly_statistics_category
  FOREIGN KEY (category) REFERENCES categories(name);
