/** 纯前端数据层的公共类型：与全栈版后端返回的结构保持一致，换回后端时页面不用改。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  metrics: string[]
  /** 登记表单实际填写的字段；缺省时用 fields。 */
  createFields?: string[]
  /** 需要登记的表单；系统签发的单据设为 false。 */
  creatable?: boolean
  /** 动作需要的附加参数：动作名 -> 参数名列表。 */
  actionParams?: Record<string, string[]>
}

export type ActionParamMap = Record<string, string>

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
