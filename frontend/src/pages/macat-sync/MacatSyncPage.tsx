import React, { useCallback, useEffect, useState } from 'react'
import {
  CheckCircle2,
  Clock,
  ExternalLink,
  KeyRound,
  Loader2,
  Play,
  RefreshCw,
  Save,
  Search,
  Sparkles,
  XCircle,
} from 'lucide-react'
import {
  getMacatSyncConfig,
  getMacatSyncItems,
  getMacatSyncLogs,
  runMacatSyncAll,
  syncSingleMacatItem,
  testMacatLogin,
  updateMacatItemMapping,
  updateMacatSyncConfig,
  type MacatSyncConfig,
  type MacatSyncItem,
  type MacatSyncLog,
} from '@/api/macatSync'
import { useUIStore } from '@/store/uiStore'
import { getApiErrorMessage } from '@/utils/apiError'

const STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  updated: { label: '已更新', cls: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30' },
  up_to_date: { label: '已最新', cls: 'bg-sky-500/15 text-sky-400 border-sky-500/30' },
  skipped: { label: '已跳过', cls: 'bg-slate-500/15 text-slate-400 border-slate-500/30' },
  failed: { label: '失败', cls: 'bg-rose-500/15 text-rose-400 border-rose-500/30' },
  pending: { label: '待检测', cls: 'bg-amber-500/15 text-amber-400 border-amber-500/30' },
}

const PAN_LABELS: Record<string, string> = {
  lanzou: '蓝奏云',
  baidu: '百度网盘',
  quark: '夸克网盘',
  aliyun: '阿里云盘',
  '123pan': '123云盘',
  ctfile: '城通网盘',
  '189': '天翼云盘',
  other: '网盘',
}

export const MacatSyncPage: React.FC = () => {
  const { addToast } = useUIStore()
  const [loading, setLoading] = useState(true)
  const [savingConfig, setSavingConfig] = useState(false)
  const [testingLogin, setTestingLogin] = useState(false)
  const [runningAll, setRunningAll] = useState(false)
  const [busyItemId, setBusyItemId] = useState<string | null>(null)

  const [config, setConfig] = useState<MacatSyncConfig | null>(null)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [enabled, setEnabled] = useState(false)
  const [startHour, setStartHour] = useState(9)
  const [endHour, setEndHour] = useState(18)
  const [notifyChannelId, setNotifyChannelId] = useState<number>(0)

  const [items, setItems] = useState<MacatSyncItem[]>([])
  const [keywordDrafts, setKeywordDrafts] = useState<Record<string, string>>({})
  const [logs, setLogs] = useState<MacatSyncLog[]>([])
  const [activeTab, setActiveTab] = useState<'items' | 'logs'>('items')

  const loadAll = useCallback(async (silent = false) => {
    if (!silent) setLoading(true)
    try {
      const [cfgRes, itemsRes, logsRes] = await Promise.all([
        getMacatSyncConfig(),
        getMacatSyncItems(),
        getMacatSyncLogs(50),
      ])
      if (cfgRes.success && cfgRes.data) {
        const c = cfgRes.data
        setConfig(c)
        if (!silent) {
          setUsername(c.macat_username || '')
          setPassword('')
          setEnabled(c.enabled)
          setStartHour(c.schedule_start_hour)
          setEndHour(c.schedule_end_hour)
          setNotifyChannelId(c.notify_channel_id || 0)
        }
      }
      if (itemsRes.success && Array.isArray(itemsRes.data)) {
        setItems(itemsRes.data)
        if (!silent) {
          const drafts: Record<string, string> = {}
          itemsRes.data.forEach((it) => {
            drafts[it.item_id] = it.search_keyword || ''
          })
          setKeywordDrafts(drafts)
        }
      }
      if (logsRes.success && Array.isArray(logsRes.data)) {
        setLogs(logsRes.data)
      }
    } catch (err) {
      if (!silent) {
        addToast({ type: 'error', message: getApiErrorMessage(err, '加载配置失败') })
      }
    } finally {
      if (!silent) setLoading(false)
    }
  }, [addToast])

  useEffect(() => {
    loadAll(false)
  }, [loadAll])

  // 后台同步运行中时每 3 秒静默轮询刷新进度
  useEffect(() => {
    if (config?.last_run_status !== 'running') return
    const timer = window.setInterval(() => {
      loadAll(true)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [config?.last_run_status, loadAll])

  const handleSaveConfig = async (regenerateNextRun = false) => {
    if (endHour <= startHour) {
      addToast({ type: 'warning', message: '结束时间必须大于开始时间' })
      return
    }
    setSavingConfig(true)
    try {
      const res = await updateMacatSyncConfig({
        enabled,
        macat_username: username.trim(),
        ...(password ? { macat_password: password } : {}),
        schedule_start_hour: startHour,
        schedule_end_hour: endHour,
        notify_channel_id: notifyChannelId > 0 ? notifyChannelId : null,
        clear_notify_channel: notifyChannelId === 0,
        regenerate_next_run: regenerateNextRun,
      })
      if (res.success && res.data) {
        setConfig(res.data)
        setPassword('')
        addToast({ type: 'success', message: res.message || '配置已保存' })
      } else {
        addToast({ type: 'error', message: res.message || '保存失败' })
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '保存配置失败') })
    } finally {
      setSavingConfig(false)
    }
  }

  const handleTestLogin = async () => {
    setTestingLogin(true)
    try {
      const res = await testMacatLogin({
        macat_username: username.trim(),
        macat_password: password,
      })
      if (res.data) setConfig(res.data)
      if (res.success) {
        setPassword('')
        addToast({ type: 'success', message: res.message || '登录成功' })
      } else {
        addToast({ type: 'error', message: res.message || '登录失败' })
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '测试登录失败') })
    } finally {
      setTestingLogin(false)
    }
  }

  const handleRunAll = async (dryRun: boolean) => {
    setRunningAll(true)
    try {
      const res = await runMacatSyncAll(dryRun)
      addToast({
        type: res.success ? 'success' : 'warning',
        message: res.message || (dryRun ? '已开始后台检测' : '已开始后台同步'),
      })
      await loadAll(true)
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '触发同步失败') })
    } finally {
      setRunningAll(false)
    }
  }

  const handleToggleItem = async (item: MacatSyncItem) => {
    try {
      const nextEnabled = !item.enabled
      const res = await updateMacatItemMapping(item.item_id, { enabled: nextEnabled })
      if (res.success) {
        setItems((prev) =>
          prev.map((x) => (x.item_id === item.item_id ? { ...x, enabled: nextEnabled } : x)),
        )
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '更新开关失败') })
    }
  }

  const handleSaveKeyword = async (itemId: string) => {
    try {
      const kw = (keywordDrafts[itemId] || '').trim()
      const res = await updateMacatItemMapping(itemId, { search_keyword: kw })
      if (res.success) {
        setItems((prev) =>
          prev.map((x) => (x.item_id === itemId ? { ...x, search_keyword: kw } : x)),
        )
        addToast({ type: 'success', message: '搜索关键词已保存' })
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '保存关键词失败') })
    }
  }

  const handleSyncSingle = async (itemId: string, dryRun: boolean) => {
    setBusyItemId(itemId)
    try {
      const res = await syncSingleMacatItem(itemId, { dry_run: dryRun })
      addToast({
        type: res.success ? 'success' : 'warning',
        message: res.message || (dryRun ? '检测完成' : '同步完成'),
      })
      await loadAll(true)
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '同步失败') })
    } finally {
      setBusyItemId(null)
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64 text-slate-400 gap-2">
        <Loader2 className="w-5 h-5 animate-spin" />
        <span>正在加载软件版本同步配置...</span>
      </div>
    )
  }

  const progressMatch = config?.last_run_summary?.match(/进度\s*(\d+)\s*\/\s*(\d+)/)
  const progressDone = progressMatch ? Number(progressMatch[1]) : 0
  const progressTotal = progressMatch ? Number(progressMatch[2]) : 0
  const progressPercent =
    progressTotal > 0 ? Math.min(100, Math.round((progressDone / progressTotal) * 100)) : 0

  return (
    <div className="space-y-6 p-4 md:p-6">
      {/* 后台同步实时进度条 */}
      {config?.last_run_status === 'running' && (
        <div className="rounded-xl border border-blue-500/30 bg-blue-500/10 p-4 space-y-2.5">
          <div className="flex items-center justify-between gap-2 text-sm">
            <div className="flex items-center gap-2 text-blue-300 font-medium">
              <Loader2 className="w-4 h-4 animate-spin shrink-0" />
              <span>{config.last_run_summary || '正在后台检测并同步（每个商品间随机停顿 5~12 秒防风控）...'}</span>
            </div>
            {progressTotal > 0 && (
              <span className="text-xs font-mono text-blue-200 shrink-0">
                {progressDone}/{progressTotal} ({progressPercent}%)
              </span>
            )}
          </div>
          <div className="w-full h-2 rounded-full bg-slate-800/80 overflow-hidden">
            <div
              className="h-full bg-blue-500 transition-all duration-500 rounded-full"
              style={{ width: `${progressTotal > 0 ? Math.max(4, progressPercent) : 15}%` }}
            />
          </div>
          <div className="text-xs text-slate-400">
            为避免触发 macat.vip 风控，每个商品之间会随机停顿 5~12 秒；页面每 3 秒自动刷新进度，你可以放心切走页面。
          </div>
        </div>
      )}

      {/* 标题栏 */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold text-slate-900 dark:text-white flex items-center gap-2">
            <Sparkles className="w-5 h-5 text-blue-500" />
            Mac 软件版本自动同步（macat.vip）
          </h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
            每天在随机时间点抓取 macat.vip 最新版本与网盘地址，自动更新关联卡券链接，并通过你的消息通知渠道推送需更新的软件和版本号。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => handleRunAll(true)}
            disabled={runningAll || config?.last_run_status === 'running'}
            className="px-3 py-2 text-sm rounded-lg border border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-1.5 disabled:opacity-50"
          >
            {(runningAll || config?.last_run_status === 'running') ? <Loader2 className="w-4 h-4 animate-spin" /> : <Search className="w-4 h-4" />}
            仅检测（不修改）
          </button>
          <button
            type="button"
            onClick={() => handleRunAll(false)}
            disabled={runningAll || config?.last_run_status === 'running'}
            className="px-4 py-2 text-sm rounded-lg bg-blue-600 hover:bg-blue-500 text-white flex items-center gap-1.5 disabled:opacity-50"
          >
            {(runningAll || config?.last_run_status === 'running') ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
            {config?.last_run_status === 'running' ? '后台同步中...' : '立即同步全部'}
          </button>
        </div>
      </div>

      {/* 配置面板 */}
      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-5 space-y-5">
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* 左：macat.vip 登录配置 */}
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-1.5">
                <KeyRound className="w-4 h-4 text-blue-500" />
                macat.vip 账号登录
              </h2>
              {config?.has_cookie ? (
                <span className="text-xs text-emerald-400 flex items-center gap-1">
                  <CheckCircle2 className="w-3.5 h-3.5" />
                  已登录缓存{config.cookie_updated_at ? ` (${config.cookie_updated_at})` : ''}
                </span>
              ) : (
                <span className="text-xs text-amber-400">未缓存登录态（需登录获取网盘地址）</span>
              )}
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="block text-xs text-slate-500 dark:text-slate-400 mb-1">账号 / 邮箱</label>
                <input
                  type="text"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="macat.vip 登录用户名或邮箱"
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100 focus:outline-none focus:border-blue-500"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 dark:text-slate-400 mb-1">
                  密码 {config?.has_password ? '（已保存，留空不修改）' : ''}
                </label>
                <input
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder={config?.has_password ? '••••••••' : '请输入登录密码'}
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100 focus:outline-none focus:border-blue-500"
                />
              </div>
            </div>

            <div className="flex items-center gap-2 pt-1">
              <button
                type="button"
                onClick={handleTestLogin}
                disabled={testingLogin}
                className="px-3 py-1.5 text-xs rounded-lg border border-blue-500/40 text-blue-500 hover:bg-blue-500/10 flex items-center gap-1.5 disabled:opacity-50"
              >
                {testingLogin ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <KeyRound className="w-3.5 h-3.5" />}
                测试登录并缓存 Cookie
              </button>
            </div>
          </div>

          {/* 右：每日随机定时策略 */}
          <div className="space-y-3">
            <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-1.5">
              <Clock className="w-4 h-4 text-blue-500" />
              每日随机执行策略
            </h2>

            <div className="flex flex-wrap items-center gap-4">
              <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(e) => setEnabled(e.target.checked)}
                  className="rounded border-slate-400 text-blue-600 focus:ring-blue-500"
                />
                启用每日随机定时同步
              </label>
              <div className="flex items-center gap-2 text-sm text-slate-600 dark:text-slate-300">
                <span>通知渠道：</span>
                <select
                  value={notifyChannelId}
                  onChange={(e) => setNotifyChannelId(Number(e.target.value))}
                  className="px-2.5 py-1 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm"
                >
                  <option value={0}>全部已启用渠道（{config?.available_channels?.length || 0} 个）</option>
                  {(config?.available_channels || []).map((ch) => (
                    <option key={ch.id} value={ch.id}>
                      {ch.name} ({ch.channel_type})
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3 text-sm text-slate-600 dark:text-slate-300">
              <span>每天随机时间段：</span>
              <select
                value={startHour}
                onChange={(e) => setStartHour(Number(e.target.value))}
                className="px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm"
              >
                {Array.from({ length: 24 }, (_, h) => (
                  <option key={h} value={h}>{String(h).padStart(2, '0')}:00</option>
                ))}
              </select>
              <span>至</span>
              <select
                value={endHour}
                onChange={(e) => setEndHour(Number(e.target.value))}
                className="px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm"
              >
                {Array.from({ length: 24 }, (_, i) => i + 1).map((h) => (
                  <option key={h} value={h}>{String(h).padStart(2, '0')}:00</option>
                ))}
              </select>
              <span className="text-xs text-slate-400">（每次执行后自动为次日重新随机）</span>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-xs text-slate-500 dark:text-slate-400">
              <div>
                下次随机执行：
                <span className="text-slate-900 dark:text-slate-200 font-medium">
                  {config?.next_run_at || (enabled ? '保存后自动生成' : '未启用')}
                </span>
                {config?.last_run_summary && (
                  <span className="ml-3">上次：{config.last_run_summary}</span>
                )}
              </div>
              <div className="flex items-center gap-2">
                {enabled && (
                  <button
                    type="button"
                    onClick={() => handleSaveConfig(true)}
                    disabled={savingConfig}
                    className="px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-1"
                  >
                    <RefreshCw className="w-3.5 h-3.5" />
                    重随下次时间
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => handleSaveConfig(false)}
                  disabled={savingConfig}
                  className="px-3.5 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white flex items-center gap-1.5 disabled:opacity-50"
                >
                  {savingConfig ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                  保存配置
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Tab 切换 */}
      <div className="flex items-center gap-2 border-b border-slate-200 dark:border-slate-800">
        <button
          type="button"
          onClick={() => setActiveTab('items')}
          className={`px-4 py-2 text-sm font-medium border-b-2 transition-colors ${
            activeTab === 'items'
              ? 'border-blue-500 text-blue-500'
              : 'border-transparent text-slate-500 hover:text-slate-300'
          }`}
        >
          商品同步列表 ({items.length})
        </button>
        <button
          type="button"
          onClick={() => setActiveTab('logs')}
          className={`px-4 py-2 text-sm font-medium border-b-2 transition-colors ${
            activeTab === 'logs'
              ? 'border-blue-500 text-blue-500'
              : 'border-transparent text-slate-500 hover:text-slate-300'
          }`}
        >
          同步日志 ({logs.length})
        </button>
      </div>

      {/* 商品映射列表 */}
      {activeTab === 'items' && (
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 overflow-x-auto">
          <table className="w-full text-sm text-left">
            <thead className="text-xs uppercase text-slate-500 dark:text-slate-400 border-b border-slate-200 dark:border-slate-800">
              <tr>
                <th className="px-4 py-3">启用</th>
                <th className="px-4 py-3">闲鱼商品 / 当前版本</th>
                <th className="px-4 py-3">关联卡券</th>
                <th className="px-4 py-3">搜索关键词（留空自动）</th>
                <th className="px-4 py-3">macat.vip 最新版本</th>
                <th className="px-4 py-3">状态</th>
                <th className="px-4 py-3 text-right">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {items.map((item) => {
                const badge = STATUS_BADGE[item.last_status] || STATUS_BADGE.pending
                const isBusy = busyItemId === item.item_id
                return (
                  <tr key={item.item_id} className="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                    <td className="px-4 py-3">
                      <input
                        type="checkbox"
                        checked={item.enabled}
                        onChange={() => handleToggleItem(item)}
                        className="rounded border-slate-400 text-blue-600 focus:ring-blue-500 cursor-pointer"
                      />
                    </td>
                    <td className="px-4 py-3">
                      <div className="font-medium text-slate-900 dark:text-slate-100">{item.title}</div>
                      <div className="text-xs text-slate-400 mt-0.5">
                        当前版本：{item.current_version || '未识别'} · ID: {item.item_id}
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      {item.cards.length > 0 ? (
                        <div className="space-y-1">
                          {item.cards.map((c) => (
                            <div key={c.id} className="text-xs text-slate-600 dark:text-slate-300">
                              {c.name}
                              {c.pan_type && (
                                <span className="ml-1.5 px-1.5 py-0.5 rounded bg-slate-200 dark:bg-slate-800 text-[11px] text-slate-500 dark:text-slate-400">
                                  {PAN_LABELS[c.pan_type] || c.pan_type}
                                </span>
                              )}
                            </div>
                          ))}
                        </div>
                      ) : (
                        <span className="text-xs text-slate-400">未关联卡券</span>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-1.5">
                        <input
                          type="text"
                          value={keywordDrafts[item.item_id] ?? ''}
                          onChange={(e) =>
                            setKeywordDrafts((prev) => ({ ...prev, [item.item_id]: e.target.value }))
                          }
                          onBlur={() => {
                            if ((keywordDrafts[item.item_id] || '').trim() !== (item.search_keyword || '')) {
                              handleSaveKeyword(item.item_id)
                            }
                          }}
                          placeholder={item.auto_keyword || '自动提取'}
                          className="w-36 px-2 py-1 text-xs rounded border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100"
                        />
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      {item.last_detected_version ? (
                        <div>
                          <div className="font-medium text-blue-500">{item.last_detected_version}</div>
                          {item.macat_post_url && (
                            <a
                              href={item.macat_post_url}
                              target="_blank"
                              rel="noreferrer"
                              className="text-xs text-slate-400 hover:text-blue-400 inline-flex items-center gap-1 max-w-[200px] truncate"
                              title={item.macat_post_title}
                            >
                              查看文章 <ExternalLink className="w-3 h-3 shrink-0" />
                            </a>
                          )}
                        </div>
                      ) : (
                        <span className="text-xs text-slate-400">-</span>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <span className={`inline-flex items-center px-2 py-0.5 text-xs rounded-full border ${badge.cls}`}>
                        {badge.label}
                      </span>
                      {item.last_message && (
                        <div className="text-xs text-slate-400 mt-1 max-w-[240px] truncate" title={item.last_message}>
                          {item.last_message}
                        </div>
                      )}
                    </td>
                    <td className="px-4 py-3 text-right whitespace-nowrap">
                      <div className="inline-flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => handleSyncSingle(item.item_id, true)}
                          disabled={isBusy}
                          className="px-2.5 py-1 text-xs rounded border border-slate-300 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50"
                        >
                          {isBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : '检测'}
                        </button>
                        <button
                          type="button"
                          onClick={() => handleSyncSingle(item.item_id, false)}
                          disabled={isBusy}
                          className="px-2.5 py-1 text-xs rounded bg-blue-600 hover:bg-blue-500 text-white disabled:opacity-50"
                        >
                          同步
                        </button>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* 同步日志 */}
      {activeTab === 'logs' && (
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 overflow-x-auto">
          <table className="w-full text-sm text-left">
            <thead className="text-xs uppercase text-slate-500 dark:text-slate-400 border-b border-slate-200 dark:border-slate-800">
              <tr>
                <th className="px-4 py-3">时间</th>
                <th className="px-4 py-3">商品</th>
                <th className="px-4 py-3">版本变化</th>
                <th className="px-4 py-3">卡券 / 消息提醒</th>
                <th className="px-4 py-3">结果说明</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {logs.length === 0 ? (
                <tr>
                  <td colSpan={5} className="px-4 py-8 text-center text-slate-400 text-sm">
                    暂无同步日志
                  </td>
                </tr>
              ) : (
                logs.map((log) => {
                  const badge = STATUS_BADGE[log.status] || STATUS_BADGE.pending
                  return (
                    <tr key={log.id} className="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                      <td className="px-4 py-3 text-xs text-slate-400 whitespace-nowrap">
                        <div>{log.created_at}</div>
                        <div className="text-[11px]">{log.trigger_type === 'scheduled' ? '定时任务' : '手动触发'}</div>
                      </td>
                      <td className="px-4 py-3">
                        <div className="font-medium text-slate-900 dark:text-slate-100">{log.new_title || log.item_title}</div>
                        <div className="text-xs text-slate-400">ID: {log.item_id}</div>
                      </td>
                      <td className="px-4 py-3 text-xs whitespace-nowrap">
                        {log.old_version || '-'} → <span className="text-blue-400 font-medium">{log.new_version || '-'}</span>
                      </td>
                      <td className="px-4 py-3 text-xs whitespace-nowrap">
                        <div className="flex items-center gap-2">
                          <span className={log.card_updated ? 'text-emerald-400' : 'text-slate-500'}>
                            {log.card_updated ? <CheckCircle2 className="w-3.5 h-3.5 inline mr-0.5" /> : <XCircle className="w-3.5 h-3.5 inline mr-0.5" />}
                            卡券
                          </span>
                          <span className={log.xianyu_synced ? 'text-emerald-400' : 'text-slate-500'}>
                            {log.xianyu_synced ? <CheckCircle2 className="w-3.5 h-3.5 inline mr-0.5" /> : <XCircle className="w-3.5 h-3.5 inline mr-0.5" />}
                            已通知
                          </span>
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        <span className={`inline-flex items-center px-2 py-0.5 text-xs rounded-full border mr-2 ${badge.cls}`}>
                          {badge.label}
                        </span>
                        <span className="text-xs text-slate-400">{log.message}</span>
                      </td>
                    </tr>
                  )
                })
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
