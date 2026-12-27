import { formatDistanceToNowStrict } from 'date-fns'

export const ago = (iso: string) => formatDistanceToNowStrict(new Date(iso), { addSuffix: true })

export const utc = (iso: string) => `${iso.slice(0, 19).replace('T', ' ')} UTC`

export function seconds(value: number | null | undefined): string {
  if (value == null) return '–'
  if (value < 90) return `${value < 10 ? value.toFixed(1) : Math.round(value)} s`
  return value < 5400 ? `${Math.round(value / 60)} min` : `${(value / 3600).toFixed(1)} h`
}

export const percent = (value: number | null | undefined) =>
  value == null ? '–' : `${Math.round(value * 100)}%`

export const words = (value: string) => value.replaceAll('_', ' ')
