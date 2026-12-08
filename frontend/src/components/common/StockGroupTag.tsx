import { STOCK_GROUP_META, type StockGroupKey } from '@/lib/lifecycle'

/** 个股分组标签（生命周期 / 涨跌停 / 不在高标池）。样式只读 STOCK_GROUP_META 这一份 */
export function StockGroupTag({ group, label }: { group: StockGroupKey; label?: string }) {
  const { label: dft, color, bgColor } = STOCK_GROUP_META[group]
  return (
    <span
      className="inline-block text-xs px-1.5 py-0.5 rounded font-medium whitespace-nowrap shrink-0"
      style={{ color, backgroundColor: bgColor, border: `1px solid ${color}30` }}
    >
      {label ?? dft}
    </span>
  )
}
