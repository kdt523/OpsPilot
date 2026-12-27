export class ApiError extends Error {
  readonly status: number
  readonly body: { incident_id?: string; message?: string }

  constructor(status: number, body: { incident_id?: string; message?: string }) {
    super(body.message ?? `HTTP ${status}`)
    this.status = status
    this.body = body
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, init)
  if (!response.ok) {
    // A proxy in front of the api answers with HTML, not with our error shape.
    const body = await response.json().catch(() => null)
    throw new ApiError(response.status, body?.error ?? {})
  }
  return response.json()
}

export const get = <T>(path: string, signal?: AbortSignal) => request<T>(path, { signal })

export const post = <T>(path: string, body: unknown) =>
  request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
