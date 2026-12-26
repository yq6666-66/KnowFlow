import { stamp, useLoad, type Row } from './api'
import { Load, Metrics, Note } from './ui'

export function RetentionPreview() {
  const inventory = useLoad('/retention/preview')
  const summary = inventory.data
  return (
    <section className="panel stack">
      <div className="between">
        <h2>数据留存预演</h2>
        <button className="ghost" disabled={inventory.loading} onClick={inventory.reload}>刷新预演</button>
      </div>
      <Load state={inventory} />
      {summary && (
        <>
          <small>只读统计 · {stamp(summary.observed_at)} · 查看不会延长保留期或触发删除</small>
          <Metrics items={[
            ['本地清理失败', summary.failed],
            ['本地超过 24 小时', summary.overdue],
            ['历史任务缺回执', summary.legacy],
            ['整体待核实', summary.unconfirmed],
          ]} />
          <details>
            <summary>查看各项到期数量</summary>
            <div className="tableWrap">
              <table>
                <thead>
                  <tr><th>对象</th><th>保留期</th><th>到期数</th></tr>
                </thead>
                <tbody>
                  {summary.items.map((row: Row) => (
                    <tr key={row.scope}>
                      <td>{row.name}</td>
                      <td>{row.hours === 24 ? '24 小时' : row.hours / 24 + ' 天'}</td>
                      <td>{row.due ?? '未登记'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
          <Note warn={summary.failed > 0 || summary.overdue > 0}>
            各项按自身时间计算，可能重复。到期数只用于复核，备份与外部回执需单独确认。
          </Note>
        </>
      )}
    </section>
  )
}
