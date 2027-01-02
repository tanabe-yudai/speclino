import type { ProjectSummary } from '@/types/project'

/** 一覧をプロジェクト（リポジトリ）で絞る選択欄。null は「すべて」。 */
export function ProjectFilterSelect({
  label,
  projects,
  value,
  onChange,
}: {
  label: string
  projects: ProjectSummary[] | null
  value: string | null
  onChange: (project: string | null) => void
}) {
  return (
    <label className="flex items-center gap-2 text-sm text-ink-2">
      {label}
      <select
        className="h-8 max-w-[14rem] rounded-md border bg-background px-2 text-sm"
        value={value ?? ''}
        onChange={(e) => onChange(e.target.value || null)}
      >
        <option value="">すべて</option>
        {(projects ?? []).map((p) => (
          <option key={p.id} value={p.repo_full_name}>
            {p.repo_full_name}
          </option>
        ))}
      </select>
    </label>
  )
}
