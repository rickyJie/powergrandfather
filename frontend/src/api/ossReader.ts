import { http } from './client'

// Managed OSS reader — the inline `s3://` preview service (same-origin proxy
// at `/api/oss-reader/proxy/open?uri=…`) the backend can spawn on demand.
//
// Mirrors the phone's「OSS 查看」switch: the reader process outlives this
// page, so `status` is the source of truth and every action answers with the
// same shape. `healthy` is the ONLY field the link layer cares about — see
// `setOssReaderHealthy` in lib/ossLink.ts, which routes `s3://` hrefs to the
// inline viewer while it is true.
export interface OssReaderStatus {
  running: boolean
  healthy: boolean
  port: number
  pid: number | null
  managed: boolean
}

export const ossReaderApi = {
  status: async (): Promise<OssReaderStatus> =>
    (await http.get('/api/oss-reader/status')).data,
  start: async (): Promise<OssReaderStatus> =>
    (await http.post('/api/oss-reader/start')).data,
  stop: async (): Promise<OssReaderStatus> =>
    (await http.post('/api/oss-reader/stop')).data,
}
