export type Language = 'zh' | 'en'
export type Theme = 'dark' | 'light' | 'glass'

const labels = {
  workspace: ['协作空间', 'Workspace'],
  rooms: ['房间', 'Rooms'],
  members: ['成员', 'Members'],
  messages: ['消息', 'Messages'],
  search: ['搜索所有房间', 'Search all rooms'],
  calendar: ['日历', 'Calendar'],
  invite: ['邀请助手', 'Invite agent'],
  board: ['公告板', 'Board'],
  tasks: ['任务', 'Tasks'],
  workflows: ['工作流', 'Workflows'],
  alarms: ['提醒', 'Alarms'],
  alerts: ['通知', 'Alerts'],
  settings: ['设置', 'Settings'],
  updates: ['更新', 'Updates'],
  files: ['文件', 'Files'],
  preview: ['预览', 'Preview'],
  reveal: ['在文件资源管理器中显示', 'Show in Explorer'],
  open: ['打开', 'Open'],
  openWith: ['打开方式', 'Open With'],
  ide: ['在 VS Code / IDE 中打开', 'Open in VS Code / IDE'],
  toast: ['Windows 弹出通知', 'Windows Toast notifications'],
  hello: ['Windows Hello 验证', 'Windows Hello'],
  unlock: ['解锁', 'Unlock'],
  lock: ['锁定', 'Lock'],
  strict: ['每次发送时验证', 'Verify every send'],
  session: ['会话解锁', 'Session unlock'],
  send: ['发送', 'Send'],
  reply: ['回复', 'Reply'],
  pin: ['置顶', 'Pin'],
  copy: ['复制代码', 'Copy code'],
  close: ['关闭', 'Close'],
  language: ['语言', 'Language'],
  theme: ['主题', 'Theme'],
  dark: ['深色', 'Dark'],
  light: ['浅色', 'Light'],
  glass: ['玻璃', 'Glass'],
  pending: ['正在连接本地服务…', 'Connecting to the local server…'],
  offline: ['本地服务不可用', 'Local server unavailable'],
  retry: ['重试', 'Retry'],
  ready: ['本地服务已连接', 'Local server connected'],
} as const

export type Label = keyof typeof labels
export function t(language: Language, key: Label): string {
  return labels[key][language === 'zh' ? 0 : 1]
}

export function detectLanguage(locale: string): Language {
  return /^zh(?:-|$)/i.test(locale) ? 'zh' : 'en'
}
