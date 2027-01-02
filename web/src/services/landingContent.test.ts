import { describe, expect, it } from 'vitest'
import * as content from './landingContent'
import { VERDICT_LABELS } from './labels'

function strings(value: unknown): string[] {
  if (typeof value === 'string') return [value]
  if (Array.isArray(value)) return value.flatMap(strings)
  if (value && typeof value === 'object') return Object.values(value).flatMap(strings)
  return []
}

const all = strings(content)

describe('landingContent', () => {
  it('「デモ」と言わない', () => {
    expect(all.filter((s) => /デモ|demo/i.test(s))).toEqual([])
  })

  it('個人の環境の値を書かない（公開リポジトリの URL は除く）', () => {
    const banned = /tanabe|example-project|6h5m3svkja|gmail\.com|run\.app/i
    expect(all.filter((s) => s !== content.REPO_URL && banned.test(s))).toEqual([])
  })

  it('リポジトリの URL は GitHub の公開リポジトリ', () => {
    expect(content.REPO_URL).toBe('https://github.com/tanabe-yudai/speclino')
  })

  it('はじめ方は 01〜04', () => {
    expect(content.STEPS.map((s) => s.number)).toEqual(['01', '02', '03', '04'])
  })

  it('エージェントの役割は 4 つで、利用者のエージェントは MCP で仕様を書ける', () => {
    expect(content.AGENT_ROLES.map((r) => r.key)).toEqual(['coding', 'writer', 'investigator', 'a2a'])
    expect(content.AGENT_ROLES[0].tools).toContain('spec_draft_save')
    expect(content.SAMPLE_SESSION.lines.map((l) => l.text).join(' ')).toContain('spec_draft_save')
  })

  it('見本の検査は 4 値だけを使い、違反には反例がある', () => {
    for (const c of content.SAMPLE_PR.checks) {
      expect(['VERIFIED_IN_SCOPE', 'VIOLATED', 'UNKNOWN', 'REVIEW']).toContain(c.verdict)
      if (c.verdict === 'VIOLATED') expect(c.counterexample).toBeTruthy()
    }
  })

  it('末尾は、提供の終了と今の使い方の一文', () => {
    expect(content.SERVICE_ENDED).toBe('作者による SpecLino の提供は 2026 年 12 月に終了しました。CLI もサーバーも、自分の環境で動かせます。')
  })

  it('4 値の名前は、画面の判定の名前と同じ', () => {
    const labels = Object.values(VERDICT_LABELS).join(' ')
    for (const name of ['適合', '違反', '未検証', '要確認']) {
      expect(content.TRUST_ITEMS[0].body).toContain(name)
      expect(labels).toContain(name)
    }
  })

  it('判定するのは検査器だと書き、エージェントが判定するようには読ませない', () => {
    expect(content.AGENTS_SECTION.hubNote).toContain('検査器')
    const agentText = strings(content.AGENT_ROLES).join(' ')
    expect(agentText).not.toMatch(/判定する|検証します/)
  })

  it('承認するのは人だと書く', () => {
    expect(content.SAMPLE_SESSION.lines.some((l) => l.kind === 'wait' && l.text.includes('人'))).toBe(true)
    expect(content.AGENTS_SECTION.human.body).toContain('承認')
  })
})
