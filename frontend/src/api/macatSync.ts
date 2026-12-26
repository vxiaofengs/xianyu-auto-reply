import { get, post, put } from '@/utils/request'
import type { ApiResponse } from '@/types'

const PREFIX = '/api/v1/macat-sync'

export interface MacatNotifyChannelOption {
  id: number
  name: string
  channel_type: string
}

export interface MacatSyncConfig {
  enabled: boolean
  macat_username: string
  has_password: boolean
  has_cookie: boolean
  cookie_updated_at: string | null
  schedule_start_hour: number
  schedule_end_hour: number
  notify_channel_id: number | null
  available_channels: MacatNotifyChannelOption[]
  has_ark_api_key?: boolean
  ark_model?: string
  ark_base_url?: string
  next_run_at: string | null
  last_run_at: string | null
  last_run_status: string
  last_run_summary: string
}

export interface MacatItemCardInfo {
  id: number
  name: string
  type: string
  pan_type: string
}

export interface MacatSyncItem {
  item_id: string
  title: string
  price: string
  current_version: string
  auto_keyword: string
  enabled: boolean
  search_keyword: string
  macat_post_url: string
  macat_post_title: string
  last_detected_version: string
  last_download_url: string
  last_download_pwd: string
  last_synced_at: string | null
  last_status: string
  last_message: string
  cards: MacatItemCardInfo[]
}

export interface MacatSyncLog {
  id: number
  batch_id: string
  trigger_type: string
  item_id: string
  item_title: string
  old_version: string
  new_version: string
  old_title: string
  new_title: string
  download_url: string
  download_pwd: string
  pan_type: string
  card_updated: boolean
  xianyu_synced: boolean
  status: string
  message: string
  created_at: string | null
}

export const getMacatSyncConfig = () =>
  get<ApiResponse<MacatSyncConfig>>(`${PREFIX}/config`)

export const updateMacatSyncConfig = (payload: {
  enabled?: boolean
  macat_username?: string
  macat_password?: string
  schedule_start_hour?: number
  schedule_end_hour?: number
  notify_channel_id?: number | null
  clear_notify_channel?: boolean
  regenerate_next_run?: boolean
  ark_api_key?: string
  ark_model?: string
  ark_base_url?: string
}) => put<ApiResponse<MacatSyncConfig>>(`${PREFIX}/config`, payload)

export const testMacatLogin = (payload: {
  macat_username?: string
  macat_password?: string
}) => post<ApiResponse<MacatSyncConfig>>(`${PREFIX}/test-login`, payload)

export const getMacatSyncItems = () =>
  get<ApiResponse<MacatSyncItem[]>>(`${PREFIX}/items`)

export const updateMacatItemMapping = (
  itemId: string,
  payload: { enabled?: boolean; search_keyword?: string },
) => put<ApiResponse>(`${PREFIX}/items/${encodeURIComponent(itemId)}`, payload)

export const runMacatSyncAll = (dryRun = false) =>
  post<ApiResponse>(`${PREFIX}/run`, { dry_run: dryRun })

export const syncSingleMacatItem = (
  itemId: string,
  payload: { dry_run?: boolean; force_update?: boolean } = {},
) => post<ApiResponse>(`${PREFIX}/items/${encodeURIComponent(itemId)}/sync`, payload)

export const getMacatSyncLogs = (limit = 50) =>
  get<ApiResponse<MacatSyncLog[]>>(`${PREFIX}/logs`, { params: { limit } })

export interface MacatCandidatePost {
  post_id: string
  post_url: string
  post_title: string
  version: string
}

export interface MacatListingFeature {
  title: string
  desc: string
}

export interface MacatListingKit {
  title: string
  full_name: string
  version: string
  tagline: string
  chip_text: string
  min_macos: string
  max_macos: string
  size: string
  language: string
  summary: string
  features: MacatListingFeature[]
  description: string
  card_name: string
  card_content: string
  cover_image: string
  screenshots: string[]
  post_url: string
  post_title: string
  download_url: string
  download_pwd: string
  posters: string[]
  image_engine?: string
  image_error?: string
  candidates: MacatCandidatePost[]
}

export const generateMacatListing = (payload: {
  keyword?: string
  post_url?: string
  render_images?: boolean
  image_engine?: 'local' | 'doubao'
}) => post<ApiResponse<MacatListingKit>>(`${PREFIX}/listing/generate`, payload)

export const rerenderMacatListingPosters = (payload: {
  title: string
  full_name: string
  version: string
  tagline: string
  chip_text: string
  min_macos: string
  max_macos: string
  size: string
  language: string
  summary: string
  features: MacatListingFeature[]
  cover_image: string
  screenshots: string[]
  image_engine?: 'local' | 'doubao'
}) => post<ApiResponse<{ posters: string[] }>>(`${PREFIX}/listing/rerender`, payload)
