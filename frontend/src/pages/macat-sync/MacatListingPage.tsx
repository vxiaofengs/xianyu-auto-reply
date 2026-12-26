import React, { useEffect, useState } from 'react'
import {
  Check,
  Copy,
  Download,
  ExternalLink,
  Image as ImageIcon,
  KeyRound,
  Loader2,
  RefreshCw,
  Save,
  Search,
  Sparkles,
} from 'lucide-react'
import {
  generateMacatListing,
  getMacatSyncConfig,
  rerenderMacatListingPosters,
  updateMacatSyncConfig,
  type MacatCandidatePost,
  type MacatListingKit,
} from '@/api/macatSync'
import { useUIStore } from '@/store/uiStore'
import { getApiErrorMessage } from '@/utils/apiError'

const POSTER_LABELS = ['图1 · 16:9 横版主图（24小时自动发货）', '图2 · 16:9 横版功能介绍']

export const MacatListingPage: React.FC = () => {
  const { addToast } = useUIStore()
  const [keyword, setKeyword] = useState('')
  const [imageEngine, setImageEngine] = useState<'local' | 'doubao'>('local')
  const [generating, setGenerating] = useState(false)
  const [rerendering, setRerendering] = useState(false)
  const [copiedKey, setCopiedKey] = useState<string | null>(null)

  // 火山方舟豆包 Seedream API 配置
  const [showArkPanel, setShowArkPanel] = useState(false)
  const [hasArkKey, setHasArkKey] = useState(false)
  const [arkApiKey, setArkApiKey] = useState('')
  const [arkModel, setArkModel] = useState('doubao-seedream-3-0-t2i-250415')
  const [arkBaseUrl, setArkBaseUrl] = useState('https://ark.cn-beijing.volces.com/api/v3')
  const [savingArk, setSavingArk] = useState(false)

  const [kit, setKit] = useState<MacatListingKit | null>(null)
  const [candidates, setCandidates] = useState<MacatCandidatePost[]>([])
  const [previewImg, setPreviewImg] = useState<string | null>(null)

  useEffect(() => {
    getMacatSyncConfig()
      .then((res) => {
        if (res.success && res.data) {
          setHasArkKey(Boolean(res.data.has_ark_api_key))
          if (res.data.ark_model) setArkModel(res.data.ark_model)
          if (res.data.ark_base_url) setArkBaseUrl(res.data.ark_base_url)
        }
      })
      .catch(() => {})
  }, [])

  const handleSaveArk = async () => {
    setSavingArk(true)
    try {
      const res = await updateMacatSyncConfig({
        ...(arkApiKey.trim() ? { ark_api_key: arkApiKey.trim() } : {}),
        ark_model: arkModel.trim(),
        ark_base_url: arkBaseUrl.trim(),
      })
      if (res.success && res.data) {
        setHasArkKey(Boolean(res.data.has_ark_api_key))
        setArkApiKey('')
        addToast({ type: 'success', message: '火山方舟豆包 API 配置已保存' })
      } else {
        addToast({ type: 'error', message: res.message || '保存失败' })
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '保存配置失败') })
    } finally {
      setSavingArk(false)
    }
  }

  const handleGenerate = async (postUrl = '') => {
    const kw = keyword.trim()
    if (!kw && !postUrl) {
      addToast({ type: 'warning', message: '请先输入软件名称（如 App Cleaner、Downie、Paste）' })
      return
    }
    if (imageEngine === 'doubao' && !hasArkKey) {
      setShowArkPanel(true)
      addToast({ type: 'warning', message: '使用豆包 Seedream AI 生图前，请先填写并保存火山方舟 API Key' })
      return
    }
    setGenerating(true)
    try {
      const res = await generateMacatListing({
        keyword: postUrl ? '' : kw,
        post_url: postUrl,
        render_images: true,
        image_engine: imageEngine,
      })
      if (res.success && res.data) {
        setKit(res.data)
        if (res.data.candidates && res.data.candidates.length > 0) {
          setCandidates(res.data.candidates)
        }
        addToast({
          type: res.data.image_error ? 'warning' : 'success',
          message: res.message || '素材已生成',
        })
      } else {
        addToast({ type: 'error', message: res.message || '生成失败' })
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '抓取生成失败') })
    } finally {
      setGenerating(false)
    }
  }

  const handleRerender = async (engineOverride?: 'local' | 'doubao') => {
    if (!kit) return
    const targetEngine = engineOverride || imageEngine
    if (targetEngine === 'doubao' && !hasArkKey) {
      setShowArkPanel(true)
      addToast({ type: 'warning', message: '请先配置火山方舟 API Key' })
      return
    }
    setRerendering(true)
    try {
      const res = await rerenderMacatListingPosters({
        title: kit.title,
        full_name: kit.full_name,
        version: kit.version,
        tagline: kit.tagline,
        chip_text: kit.chip_text,
        min_macos: kit.min_macos,
        max_macos: kit.max_macos,
        size: kit.size,
        language: kit.language,
        summary: kit.summary,
        features: kit.features,
        cover_image: kit.cover_image,
        screenshots: kit.screenshots,
        image_engine: targetEngine,
      })
      if (res.success && res.data?.posters?.length) {
        setKit((prev) => (prev ? { ...prev, posters: res.data!.posters, image_engine: targetEngine } : prev))
        addToast({ type: 'success', message: res.message || '已重新生成 2 张 16:9 横版图' })
      } else {
        addToast({ type: 'error', message: res.message || '重新生成失败' })
      }
    } catch (err) {
      addToast({ type: 'error', message: getApiErrorMessage(err, '重新生成失败') })
    } finally {
      setRerendering(false)
    }
  }

  const copyText = async (key: string, text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedKey(key)
      addToast({ type: 'success', message: `已复制${label}` })
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1800)
    } catch {
      addToast({ type: 'error', message: '复制失败，请手动选中复制' })
    }
  }

  const downloadImage = (url: string, idx: number) => {
    const a = document.createElement('a')
    a.href = url
    const base = (kit?.title || 'mac-software').replace(/[\\/:*?"<>|\s]+/g, '_')
    a.download = `${base}_${idx + 1}.png`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
  }

  return (
    <div className="space-y-6 p-4 md:p-6">
      {/* 标题与检索栏 */}
      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-5 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-xl font-semibold text-slate-900 dark:text-white flex items-center gap-2">
              <Sparkles className="w-5 h-5 text-blue-500" />
              上架素材生成（macat.vip）
            </h1>
            <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
              输入软件名自动抓取 macat.vip 最新信息，生成统一标准格式的闲鱼标题、宝贝描述、卡券文案与 2 张 16:9 豆包风横版商品图。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <div className="inline-flex rounded-lg border border-slate-300 dark:border-slate-700 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setImageEngine('local')}
                className={`px-3 py-1.5 rounded-md transition-colors ${
                  imageEngine === 'local'
                    ? 'bg-blue-600 text-white'
                    : 'text-slate-500 dark:text-slate-300 hover:text-white'
                }`}
              >
                本地豆包风（免费 16:9）
              </button>
              <button
                type="button"
                onClick={() => setImageEngine('doubao')}
                className={`px-3 py-1.5 rounded-md transition-colors ${
                  imageEngine === 'doubao'
                    ? 'bg-emerald-600 text-white'
                    : 'text-slate-500 dark:text-slate-300 hover:text-white'
                }`}
              >
                豆包 Seedream AI
              </button>
            </div>
            <button
              type="button"
              onClick={() => setShowArkPanel((v) => !v)}
              className="px-3 py-1.5 text-xs rounded-lg border border-slate-300 dark:border-slate-700 text-slate-400 hover:text-slate-200 flex items-center gap-1"
            >
              <KeyRound className="w-3.5 h-3.5" />
              豆包 API {hasArkKey ? '✓' : ''}
            </button>
          </div>
        </div>

        {/* 火山方舟豆包 Seedream API 配置折叠面板 */}
        {showArkPanel && (
          <div className="rounded-lg border border-slate-700/80 bg-slate-950/60 p-4 space-y-3 text-xs">
            <div className="flex items-center justify-between">
              <span className="font-medium text-slate-200">火山方舟（豆包 Seedream）API 配置</span>
              <span className="text-slate-400">
                {hasArkKey ? '已保存 API Key（留空不覆盖）' : '在 console.volcengine.com/ark 申请 API Key'}
              </span>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div>
                <label className="block text-slate-400 mb-1">API Key</label>
                <input
                  type="password"
                  value={arkApiKey}
                  onChange={(e) => setArkApiKey(e.target.value)}
                  placeholder={hasArkKey ? '••••••••（已保存）' : '填入火山方舟 API Key'}
                  className="w-full px-2.5 py-1.5 rounded border border-slate-700 bg-slate-900 text-slate-100"
                />
              </div>
              <div>
                <label className="block text-slate-400 mb-1">模型名 / 接入点 ID</label>
                <input
                  type="text"
                  value={arkModel}
                  onChange={(e) => setArkModel(e.target.value)}
                  placeholder="doubao-seedream-3-0-t2i-250415 或 ep-xxxx"
                  className="w-full px-2.5 py-1.5 rounded border border-slate-700 bg-slate-900 text-slate-100"
                />
              </div>
              <div>
                <label className="block text-slate-400 mb-1">API Base URL</label>
                <input
                  type="text"
                  value={arkBaseUrl}
                  onChange={(e) => setArkBaseUrl(e.target.value)}
                  className="w-full px-2.5 py-1.5 rounded border border-slate-700 bg-slate-900 text-slate-100"
                />
              </div>
            </div>
            <div className="flex justify-end">
              <button
                type="button"
                onClick={handleSaveArk}
                disabled={savingArk}
                className="px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white flex items-center gap-1.5 disabled:opacity-50"
              >
                {savingArk ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                保存豆包配置
              </button>
            </div>
          </div>
        )}

        <form
          onSubmit={(e) => {
            e.preventDefault()
            handleGenerate('')
          }}
          className="flex flex-wrap items-center gap-3"
        >
          <div className="relative flex-1 min-w-[240px]">
            <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              placeholder="输入 Mac 软件名，例如：App Cleaner、MacCleaner Pro、Downie、AlDente Pro..."
              className="w-full pl-9 pr-4 py-2.5 text-sm rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100 focus:outline-none focus:border-blue-500"
            />
          </div>
          <button
            type="submit"
            disabled={generating}
            className="px-5 py-2.5 text-sm font-medium rounded-lg bg-blue-600 hover:bg-blue-500 text-white flex items-center gap-2 disabled:opacity-50"
          >
            {generating ? <Loader2 className="w-4 h-4 animate-spin" /> : <Sparkles className="w-4 h-4" />}
            {generating ? '抓取并生图中...' : '抓取并生成素材'}
          </button>
        </form>

        {/* 候选文章切换 */}
        {candidates.length > 1 && (
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="text-slate-400">匹配候选：</span>
            {candidates.slice(0, 6).map((c) => {
              const active = kit?.post_url === c.post_url
              return (
                <button
                  key={c.post_url}
                  type="button"
                  disabled={generating}
                  onClick={() => handleGenerate(c.post_url)}
                  className={`px-2.5 py-1 rounded-full border transition-colors ${
                    active
                      ? 'bg-blue-500/20 border-blue-500/50 text-blue-300'
                      : 'border-slate-300 dark:border-slate-700 text-slate-500 dark:text-slate-400 hover:border-blue-500/40'
                  }`}
                  title={c.post_title}
                >
                  {c.post_title.length > 26 ? `${c.post_title.slice(0, 26)}...` : c.post_title}
                </button>
              )
            })}
          </div>
        )}
      </div>

      {/* 生成结果区 */}
      {kit && (
        <div className="grid grid-cols-1 xl:grid-cols-12 gap-6">
          {/* 左列：商品标题、宝贝描述、卡券文案 */}
          <div className="xl:col-span-6 space-y-5">
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-5 space-y-3">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">商品标题</h2>
                  <span className="text-xs text-slate-400">{kit.title.length}/30</span>
                </div>
                <div className="flex items-center gap-2">
                  {kit.post_url && (
                    <a
                      href={kit.post_url}
                      target="_blank"
                      rel="noreferrer"
                      className="text-xs text-blue-400 hover:underline inline-flex items-center gap-1"
                    >
                      查看源文章 <ExternalLink className="w-3 h-3" />
                    </a>
                  )}
                  <button
                    type="button"
                    onClick={() => copyText('title', kit.title, '商品标题')}
                    className="px-2.5 py-1 text-xs rounded-lg bg-blue-600/15 text-blue-400 hover:bg-blue-600/25 flex items-center gap-1"
                  >
                    {copiedKey === 'title' ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                    复制标题
                  </button>
                </div>
              </div>
              <input
                type="text"
                maxLength={30}
                value={kit.title}
                onChange={(e) => setKit({ ...kit, title: e.target.value })}
                className="w-full px-3 py-2 text-sm rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100"
              />
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs text-slate-400">
                <div>版本：<span className="text-slate-200">{kit.version || '-'}</span></div>
                <div>芯片：<span className="text-slate-200">{kit.chip_text}</span></div>
                <div>系统：<span className="text-slate-200">macOS {kit.min_macos}~{kit.max_macos}</span></div>
                <div>大小：<span className="text-slate-200">{kit.size}</span></div>
              </div>
            </div>

            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-5 space-y-3">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">宝贝描述</h2>
                  <span className="text-xs text-slate-400">{kit.description.length}/1500</span>
                </div>
                <button
                  type="button"
                  onClick={() => copyText('desc', kit.description, '宝贝描述')}
                  className="px-2.5 py-1 text-xs rounded-lg bg-blue-600/15 text-blue-400 hover:bg-blue-600/25 flex items-center gap-1"
                >
                  {copiedKey === 'desc' ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                  复制描述
                </button>
              </div>
              <textarea
                rows={13}
                value={kit.description}
                onChange={(e) => setKit({ ...kit, description: e.target.value })}
                className="w-full px-3 py-2.5 text-sm leading-relaxed rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100 font-sans"
              />
            </div>

            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-5 space-y-3">
              <div className="flex items-center justify-between">
                <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  卡券名称 & 发货文案
                  <span className="ml-2 text-xs font-normal text-slate-400">
                    {kit.download_url ? '已自动填入最新网盘链接' : '未登录或无网盘链接，可手动补充'}
                  </span>
                </h2>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => copyText('card_name', kit.card_name, '卡券名称')}
                    className="px-2.5 py-1 text-xs rounded-lg border border-slate-300 dark:border-slate-700 text-slate-300 hover:bg-slate-800 flex items-center gap-1"
                  >
                    {copiedKey === 'card_name' ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                    复制卡券名
                  </button>
                  <button
                    type="button"
                    onClick={() => copyText('card_content', kit.card_content, '卡券发货文案')}
                    className="px-2.5 py-1 text-xs rounded-lg bg-emerald-600/15 text-emerald-400 hover:bg-emerald-600/25 flex items-center gap-1"
                  >
                    {copiedKey === 'card_content' ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                    复制卡券内容
                  </button>
                </div>
              </div>
              <textarea
                rows={7}
                value={kit.card_content}
                onChange={(e) => setKit({ ...kit, card_content: e.target.value })}
                className="w-full px-3 py-2 text-xs leading-relaxed rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100"
              />
            </div>
          </div>

          {/* 右列：2 张 16:9 豆包风横版商品图 */}
          <div className="xl:col-span-6 space-y-5">
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-5 space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-1.5">
                  <ImageIcon className="w-4 h-4 text-blue-500" />
                  16:9 横版商品图（{kit.image_engine === 'doubao' ? '豆包 Seedream AI' : '本地豆包风 1920×1080'}）
                </h2>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => handleRerender()}
                    disabled={rerendering}
                    className="px-3 py-1.5 text-xs rounded-lg border border-slate-300 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-1.5 disabled:opacity-50"
                  >
                    {rerendering ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
                    重新生图
                  </button>
                  {kit.posters.length > 0 && (
                    <button
                      type="button"
                      onClick={() => kit.posters.forEach((u, i) => window.setTimeout(() => downloadImage(u, i), i * 250))}
                      className="px-3 py-1.5 text-xs rounded-lg bg-blue-600 hover:bg-blue-500 text-white flex items-center gap-1.5"
                    >
                      <Download className="w-3.5 h-3.5" />
                      全部下载
                    </button>
                  )}
                </div>
              </div>

              {/* 海报微调项 */}
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                <div>
                  <label className="block text-slate-400 mb-1">海报软件名</label>
                  <input
                    type="text"
                    value={kit.full_name}
                    onChange={(e) => setKit({ ...kit, full_name: e.target.value })}
                    className="w-full px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-slate-400 mb-1">海报副标题</label>
                  <input
                    type="text"
                    value={kit.tagline}
                    onChange={(e) => setKit({ ...kit, tagline: e.target.value })}
                    className="w-full px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-slate-100"
                  />
                </div>
              </div>

              {/* 2 张 16:9 横版海报展示 */}
              {kit.posters.length > 0 ? (
                <div className="space-y-4">
                  {kit.posters.map((url, idx) => (
                    <div
                      key={url}
                      className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-hidden bg-slate-950/40"
                    >
                      <button
                        type="button"
                        onClick={() => setPreviewImg(url)}
                        className="aspect-video w-full overflow-hidden bg-slate-900 block hover:opacity-95 transition-opacity"
                      >
                        <img src={url} alt={POSTER_LABELS[idx] || `图${idx + 1}`} className="w-full h-full object-cover" />
                      </button>
                      <div className="px-3.5 py-2.5 flex items-center justify-between text-xs">
                        <span className="text-slate-300 font-medium">{POSTER_LABELS[idx] || `图 ${idx + 1}`}</span>
                        <button
                          type="button"
                          onClick={() => downloadImage(url, idx)}
                          className="text-blue-400 hover:text-blue-300 inline-flex items-center gap-1"
                        >
                          <Download className="w-3.5 h-3.5" />
                          下载 PNG
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="py-12 text-center text-sm text-slate-400">
                  {kit.image_error ? `生图失败：${kit.image_error}` : '暂无渲染图片'}
                </div>
              )}

              {/* 源文章原图素材 */}
              {(kit.cover_image || kit.screenshots.length > 0) && (
                <div className="pt-3 border-t border-slate-200 dark:border-slate-800 space-y-2">
                  <div className="text-xs text-slate-400">源文章原图素材（点击可放大）：</div>
                  <div className="flex flex-wrap gap-2">
                    {[kit.cover_image, ...kit.screenshots].filter(Boolean).slice(0, 5).map((imgUrl, i) => (
                      <button
                        key={imgUrl}
                        type="button"
                        onClick={() => setPreviewImg(imgUrl)}
                        className="w-16 h-16 rounded-lg overflow-hidden border border-slate-700 hover:border-blue-500"
                      >
                        <img src={imgUrl} alt={`原图${i + 1}`} className="w-full h-full object-cover" />
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* 大图预览弹窗 */}
      {previewImg && (
        <div
          onClick={() => setPreviewImg(null)}
          className="fixed inset-0 z-50 bg-black/85 flex items-center justify-center p-6 cursor-zoom-out"
        >
          <img
            src={previewImg}
            alt="预览大图"
            className="max-w-full max-h-[90vh] rounded-2xl shadow-2xl"
          />
        </div>
      )}
    </div>
  )
}
