import { supabase } from '@/lib/supabase'
import PartyCategoryHeatmap, { type HeatmapData } from '@/components/PartyCategoryHeatmap'

export const dynamic = 'force-dynamic'

// 대표발의 건수가 이보다 적은 정당은 몇 건에 배율이 크게 흔들리므로 히트맵에서 분리
const MIN_PARTY_BILLS = 30
// 정당이 아닌 묶음 — 하나의 '성향'으로 보여주면 오해 소지가 있어 히트맵에서 분리
const NON_PARTY = new Set(['무소속', '미확인'])
// 분류되지 않은 법안은 분야 비교에서 제외
const EXCLUDED_CATEGORY = '미분류'

type StatRow = { ym: string; party: string; category: string; rst_bill_count: number }

async function fetchAllStats(): Promise<StatRow[]> {
  // Supabase는 요청당 최대 1000행 — 월이 쌓이면 넘어가므로 끝까지 페이지 조회
  const PAGE = 1000
  const rows: StatRow[] = []
  for (let from = 0; ; from += PAGE) {
    const { data, error } = await supabase
      .from('party_category_statistics')
      .select('ym, party, category, rst_bill_count')
      .order('ym').order('party').order('category')
      .range(from, from + PAGE - 1)
    if (error) throw new Error(error.message)
    rows.push(...(data ?? []))
    if (!data || data.length < PAGE) return rows
  }
}

function buildHeatmap(rows: StatRow[]): HeatmapData {
  const cell = new Map<string, number>()          // `${party}|${category}` → 대표발의 수
  const partyTotal = new Map<string, number>()
  const categoryTotal = new Map<string, number>()
  let total = 0
  const months = new Set<string>()
  let excluded = 0

  for (const r of rows) {
    months.add(r.ym)
    if (r.category === EXCLUDED_CATEGORY) { excluded += r.rst_bill_count; continue }
    const key = `${r.party}|${r.category}`
    cell.set(key, (cell.get(key) ?? 0) + r.rst_bill_count)
    partyTotal.set(r.party, (partyTotal.get(r.party) ?? 0) + r.rst_bill_count)
    categoryTotal.set(r.category, (categoryTotal.get(r.category) ?? 0) + r.rst_bill_count)
    total += r.rst_bill_count
  }

  const categories = [...categoryTotal.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([name, n]) => ({ name, share: total ? n / total : 0 }))

  const byCount = [...partyTotal.entries()].sort((a, b) => b[1] - a[1])
  const toParty = ([name, n]: [string, number]) => ({
    name,
    total: n,
    cells: categories.map(c => {
      const count = cell.get(`${name}|${c.name}`) ?? 0
      const share = n ? count / n : 0
      return { category: c.name, count, share, ratio: c.share ? share / c.share : 0 }
    }),
  })

  const sortedMonths = [...months].sort()
  return {
    parties: byCount.filter(([p, n]) => n >= MIN_PARTY_BILLS && !NON_PARTY.has(p)).map(toParty),
    others:  byCount.filter(([p, n]) => n <  MIN_PARTY_BILLS ||  NON_PARTY.has(p)).map(toParty),
    categories,
    total,
    excluded,
    period: sortedMonths.length ? [sortedMonths[0], sortedMonths[sortedMonths.length - 1]] : null,
    minPartyBills: MIN_PARTY_BILLS,
  }
}

export default async function BillsStatsPage() {
  const data = buildHeatmap(await fetchAllStats())

  return (
    <main className="max-w-3xl mx-auto px-4 pt-[116px] pb-16">
      <div className="mb-6">
        <h1 className="text-xl font-bold text-slate-800">정당별 발의 성향</h1>
        <p className="text-sm text-slate-500 mt-1">
          각 정당이 어떤 분야의 법안을 국회 평균보다 많이 대표발의했는지 보여줍니다.
        </p>
      </div>
      <PartyCategoryHeatmap data={data} />
    </main>
  )
}
