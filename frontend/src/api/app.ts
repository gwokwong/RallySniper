/**
 * 应用元信息（版本号等）：页面底部展示用。
 * 版本号唯一来源是后端 VERSION 文件，不在前端硬编码。
 */
import request from '@/utils/http'

export interface AppVersion {
  /** VERSION 文件里的版本号，如 2.0.1 */
  version: string
  /** 展示用文本：v2.0.1 · a1b2c3d */
  label: string
  git_hash: string
  git_branch: string
  /** 后端进程启动时间，用于判断改完是否重启过 */
  started_at: string
}

/** 版本信息（轻量接口，不依赖行情源） */
export function fetchAppVersion() {
  return request.get<AppVersion>({ url: '/api/version' })
}
