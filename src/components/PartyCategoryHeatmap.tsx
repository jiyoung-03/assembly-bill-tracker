'use client'

import { useState } from 'react'

export type HeatmapCell  = { category: string; count: number; share: number; ratio: number }
export type HeatmapParty = { name: string; total: number; cells: HeatmapCell[] }
export type HeatmapData = {
  parties:       HeatmapParty[]   // 히트맵에 그리는 정당 (대표발의 minPartyBills건 이상)
  others:        HeatmapParty[]   // 표본이 적은 정당 · 무소속 (히트맵 밖에 건수만 표시)
  categories:    { name: string; share: number }[]   // 전체 평균 비율 내림차순
  total:         number
  excluded:      number           // 미분류로 제외한 대표발의 수
  period:        [string, string] | null
  minPartyBills: number
}

// 평균 대비 배율 구간 — 평균 이하는 아주 옅은 보라, 평균보다 많을수록 진한 보라.
// 빨강·파랑은 정당 상징색과 겹쳐 오해를 부르므로 쓰지 않음 (dataviz validate_palette --ordinal 통과)
const BINS = [
  { min: 3.0,  color: '#4a1d9e', ink: '#ffffff', label: '3배 이상' },
  { min: 2.0,  color: '#6538d8', ink: '#ffffff', label: '2~3배' },
  { min: 1.5,  color: '#7f5ced', ink: '#ffffff', label: '1.5~2배' },
  { min: 1.25, color: '#9a80f4', ink: '#1e1b4b', label: '1.25~1.5배' },
  { min: 1.0,  color: '#b4a2f8', ink: '#1e1b4b', label: '1~1.25배' },
]
const AT_OR_BELOW = { color: '#ede9fe', ink: '#64748b', label: '평균 이하' }
// 발의 0건 — 색 대신 흰 바탕 + 점선 테두리 + '0' 표시로 '평균 이하'(옅은 보라 채움)와 구분
const NONE = { color: '#ffffff', ink: '#94a3b8', label: '발의 없음' }
const NONE_BORDER = 'border border-dashed border-slate-300'
const LABEL_MIN_RATIO = 1.5   // 이 이상인 칸에만 배율 숫자를 표시 (모든 칸에 숫자를 쓰면 읽기 어려움)
const SUMMARY_MIN_COUNT = 3   // 정당별 요약에서 1~2건짜리 분야는 우연일 수 있어 제외

function binOf(cell: HeatmapCell) {
  if (cell.count === 0) return NONE
  const ratio = cell.ratio
  if (ratio <= 1.0) return AT_OR_BELOW
  return BINS.find(b => ratio >= b.min) ?? BINS[BINS.length - 1]
}

const pct = (v: number) => `${(v * 100).toFixed(1)}%`
const fmtYm = (ym: string) => { const [y, m] = ym.split('-'); return `${y}년 ${parseInt(m)}월` }

function describe(party: HeatmapParty, cell: HeatmapCell, avg: number) {
  const head = `${party.name}은 ${cell.category} 분야 법안을 ${cell.count}건 대표발의했어요 (당 법안의 ${pct(cell.share)}).`
  if (cell.count === 0) return `${party.name}은 이 기간 ${cell.category} 분야 법안을 대표발의하지 않았어요. (전체 평균 ${pct(avg)})`
  if (cell.ratio <= 1.0) return `${head} 전체 평균 ${pct(avg)}과 비슷하거나 적어요.`
  return `${head} 전체 평균 ${pct(avg)}의 ${cell.ratio.toFixed(1)}배예요.`
}

export default function PartyCategoryHeatmap({ data }: { data: HeatmapData }) {
  const [selected, setSelected] = useState<{ p: number; c: number } | null>(null)

  if (!data.parties.length) {
    return <p className="text-xs text-slate-400 text-center py-6">데이터가 없습니다.</p>
  }

  const cols = data.parties.length
  const sel = selected && {
    party: data.parties[selected.p],
    cell:  data.parties[selected.p].cells[selected.c],
    avg:   data.categories[selected.c].share,
  }

  return (
    <div>
      {/* 기준 */}
      <p className="text-xs text-slate-400 mb-4">
        {data.period && `${fmtYm(data.period[0])} ~ ${fmtYm(data.period[1])} · `}
        대표발의 {data.total.toLocaleString()}건 기준 · 정당은 발의 당시 소속 · ※AI가 분류한 분야 기준
        {data.excluded > 0 && ` (미분류 ${data.excluded}건 제외)`}
      </p>

      {/* 읽는 법 */}
      <div className="rounded-xl border border-slate-100 bg-slate-50 p-4 mb-4">
        <h2 className="text-sm font-bold text-slate-700 mb-1">읽는 법</h2>
        <p className="text-xs text-slate-600 leading-relaxed">
          칸이 <b className="text-slate-800">진할수록</b> 그 정당이 해당 분야 법안을 <b className="text-slate-800">국회 전체 평균보다 많이</b> 냈다는 뜻이에요.
          예를 들어 <b className="text-slate-800">2.0</b>은 평균보다 2배 많이 냈다는 뜻입니다. 아주 옅은 보라색 칸은 냈지만 평균보다 적은 분야, 점선 칸(0)은 한 건도 내지 않은 분야예요. 칸을 누르면 자세한 숫자가 나와요.
        </p>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 mt-3" aria-label="색 범례">
          {[NONE, AT_OR_BELOW, ...[...BINS].reverse()].map(b => (
            <span key={b.label} className="flex items-center gap-1.5 text-xs text-slate-600">
              <span
                className={`inline-block w-3.5 h-3.5 rounded-[4px] ${b === NONE ? NONE_BORDER : 'border border-slate-200'}`}
                style={{ background: b.color }}
              />
              {b.label}
            </span>
          ))}
        </div>
      </div>

      {/* 선택한 칸 설명 */}
      <div className="min-h-[52px] rounded-xl border border-violet-100 bg-white px-4 py-3 mb-3" aria-live="polite">
        {sel
          ? <p className="text-sm text-slate-700 leading-relaxed">{describe(sel.party, sel.cell, sel.avg)}</p>
          : <p className="text-sm text-slate-400">칸을 누르거나 마우스를 올려 보세요.</p>}
      </div>

      {/* 히트맵: 행 = 분야, 열 = 정당 (모바일 폭에 맞춰 분야를 세로로) */}
      <div className="overflow-x-auto -mx-4 px-4 mb-8">
        <div
          role="grid"
          aria-label="정당별 분야 발의 성향 히트맵"
          className="grid gap-[2px] min-w-[320px]"
          style={{ gridTemplateColumns: `72px repeat(${cols}, minmax(56px, 1fr))` }}
        >
          <div />
          {data.parties.map(p => (
            <div key={p.name} role="columnheader" className="text-center pb-1.5">
              <p className="text-xs font-semibold text-slate-700 leading-tight break-keep">{p.name}</p>
              <p className="text-[11px] text-slate-400">{p.total.toLocaleString()}건</p>
            </div>
          ))}

          {data.categories.map((c, ci) => (
            <div key={c.name} role="row" className="contents">
              <div role="rowheader" className="text-xs text-slate-600 flex items-center justify-end pr-2 truncate" title={c.name}>
                {c.name}
              </div>
              {data.parties.map((p, pi) => {
                const cell = p.cells[ci]
                const bin = binOf(cell)
                const none = cell.count === 0
                const isSel = selected?.p === pi && selected?.c === ci
                return (
                  <button
                    key={p.name}
                    type="button"
                    role="gridcell"
                    aria-label={describe(p, cell, c.share)}
                    onMouseEnter={() => setSelected({ p: pi, c: ci })}
                    onFocus={() => setSelected({ p: pi, c: ci })}
                    onClick={() => setSelected({ p: pi, c: ci })}
                    className={`h-8 rounded-[4px] text-[11px] font-semibold tabular-nums transition-shadow ${
                      none ? NONE_BORDER : ''
                    } ${isSel ? 'ring-2 ring-slate-800 ring-offset-1' : ''}`}
                    style={{ background: bin.color, color: bin.ink }}
                  >
                    {none ? '0' : cell.ratio >= LABEL_MIN_RATIO ? cell.ratio.toFixed(1) : ''}
                  </button>
                )
              })}
            </div>
          ))}
        </div>
      </div>

      {/* 정당별 요약 */}
      <h2 className="text-base font-bold text-slate-700 mb-3">정당별로 평균보다 많이 낸 분야</h2>
      <ul className="flex flex-col divide-y divide-slate-100 mb-8">
        {data.parties.map(p => {
          const top = p.cells
            .filter(c => c.ratio > 1 && c.count >= SUMMARY_MIN_COUNT)
            .sort((a, b) => b.ratio - a.ratio)
            .slice(0, 3)
          return (
            <li key={p.name} className="py-3">
              <p className="text-sm font-semibold text-slate-800">{p.name} <span className="text-xs font-normal text-slate-400">{p.total.toLocaleString()}건</span></p>
              <p className="text-sm text-slate-600 mt-0.5">
                {top.length
                  ? top.map(c => `${c.category} ${c.ratio.toFixed(1)}배 (${c.count}건)`).join(' · ')
                  : '모든 분야가 평균과 비슷해요'}
              </p>
            </li>
          )
        })}
      </ul>

      {/* 표본이 적은 정당 · 무소속 */}
      {data.others.length > 0 && (
        <div className="rounded-xl border border-slate-100 p-4 mb-8">
          <h2 className="text-sm font-bold text-slate-700 mb-1">히트맵에서 제외한 정당</h2>
          <p className="text-xs text-slate-500 mb-3 leading-relaxed">
            대표발의가 {data.minPartyBills}건 미만이면 몇 건만으로 배율이 크게 흔들려 비교에서 뺐어요.
            무소속은 정당이 아니라 서로 다른 의원들의 묶음이라 따로 표시합니다.
          </p>
          <ul className="space-y-2">
            {data.others.map(p => (
              <li key={p.name} className="text-sm text-slate-600">
                <span className="font-semibold text-slate-800">{p.name}</span>{' '}
                <span className="text-xs text-slate-400">{p.total}건</span>{' — '}
                {p.cells.filter(c => c.count > 0).sort((a, b) => b.count - a.count).slice(0, 4)
                  .map(c => `${c.category} ${c.count}건`).join(', ')}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* 숫자로 보기 (표) */}
      <details className="rounded-xl border border-slate-100 p-4">
        <summary className="text-sm font-semibold text-slate-700 cursor-pointer">숫자로 보기</summary>
        <div className="overflow-x-auto mt-3">
          <table className="text-xs text-slate-600 tabular-nums">
            <thead>
              <tr className="text-slate-500">
                <th className="text-left font-medium pr-3 py-1">분야</th>
                <th className="text-right font-medium pr-3 py-1">전체 평균</th>
                {data.parties.map(p => <th key={p.name} className="text-right font-medium pr-3 py-1 whitespace-nowrap">{p.name}</th>)}
              </tr>
            </thead>
            <tbody>
              {data.categories.map((c, ci) => (
                <tr key={c.name} className="border-t border-slate-100">
                  <td className="pr-3 py-1 whitespace-nowrap">{c.name}</td>
                  <td className="text-right pr-3 py-1">{pct(c.share)}</td>
                  {data.parties.map(p => {
                    const cell = p.cells[ci]
                    return <td key={p.name} className="text-right pr-3 py-1 whitespace-nowrap">{cell.count}건 · {cell.ratio.toFixed(2)}배</td>
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  )
}
