import { dateLocale } from '@/lib/i18n';

// Building a date formatter costs far more than using one, and a chat asks
// for the same few on every row it draws: each is made once per language.
const formatters = new Map<string, Intl.DateTimeFormat>();
const formatter = (name: string, options: Intl.DateTimeFormatOptions) => {
  const locale = dateLocale();
  const key = `${locale ?? ''}|${name}`;
  let made = formatters.get(key);
  if (!made) {
    made = new Intl.DateTimeFormat(locale, options);
    formatters.set(key, made);
  }
  return made;
};

/** "14:05" today, "12 Nov, 14:05" on another day. */
export const fmtTime = (value?: string | number, now: Date = new Date()) => {
  if (!value) return '';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '';
  const time = formatter('time', { hour: '2-digit', minute: '2-digit', hour12: false }).format(d);
  if (d.toDateString() === now.toDateString()) return time;
  const date = d.getFullYear() !== now.getFullYear()
    ? formatter('date-year', { day: 'numeric', month: 'short', year: 'numeric' }).format(d)
    : formatter('date', { day: 'numeric', month: 'short' }).format(d);
  return `${date}, ${time}`;
};

export const fmtFullTime = (value: string | number) => {
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '' : formatter('full', { dateStyle: 'full', timeStyle: 'medium' }).format(d);
};

/** "4.2s", "42s", "3m 05s", "1h 02m". */
export const fmtTook = (ms: number) => {
  const secs = Math.max(0, ms) / 1000;
  if (secs < 10) return `${(Math.round(secs * 10) / 10).toFixed(1)}s`;
  const whole = Math.round(secs);
  if (whole < 60) return `${whole}s`;
  const mins = Math.floor(whole / 60);
  if (mins < 60) return `${mins}m ${String(whole % 60).padStart(2, '0')}s`;
  return `${Math.floor(mins / 60)}h ${String(mins % 60).padStart(2, '0')}m`;
};
