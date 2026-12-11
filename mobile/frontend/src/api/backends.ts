import { http } from './client'

export interface SessionBackend {
  name: string
  display_name: string
  enabled: boolean
  status: { usable: boolean; capabilities: string[] }
  runtime_profiles?: Array<{
    id: string
    label: string
    control: 'pty' | 'acp' | 'ndjson'
    recommended: boolean
    features: string[]
  }>
}

export async function listBackends(): Promise<SessionBackend[]> {
  return (await http.get<SessionBackend[]>('/api/backends')).data
}
