/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: 'class',
  content: ['./src/**/*.{js,ts,jsx,tsx}'],
  theme: {
    container: { center: true, padding: '2rem', screens: { '2xl': '1400px' } },
    extend: {
      // A phone turned sideways: short and wide. Used where the agents'
      // computer moves its controls to a side rail.
      // wide: room for a list, a meeting and a side column next to the app sidebar.
      screens: { side: { raw: '(orientation: landscape) and (max-height: 500px)' }, wide: '1360px' },
      colors: {
        // "Technical / Signal" tokens (CSS-var backed; theme-reactive)
        bg: 'rgb(var(--bg-rgb) / <alpha-value>)',
        panel: 'rgb(var(--panel-rgb) / <alpha-value>)',
        'panel-2': 'rgb(var(--panel-2-rgb) / <alpha-value>)',
        line: 'var(--line)',
        fg: 'rgb(var(--fg-rgb) / <alpha-value>)',
        'fg-dim': 'rgb(var(--fg-dim-rgb) / <alpha-value>)',
        accent: {
          DEFAULT: 'rgb(var(--accent-rgb) / <alpha-value>)',
          foreground: 'rgb(var(--on-accent-rgb) / <alpha-value>)',
          ink: 'rgb(var(--accent-ink-rgb) / <alpha-value>)',
        },
        danger: {
          DEFAULT: 'rgb(var(--danger-rgb) / <alpha-value>)',
          ink: 'rgb(var(--danger-ink-rgb) / <alpha-value>)',
        },
        ok: 'rgb(var(--ok-rgb) / <alpha-value>)',
        'ok-ink': 'rgb(var(--ok-ink-rgb) / <alpha-value>)',
        warn: {
          DEFAULT: 'rgb(var(--warn-rgb) / <alpha-value>)',
          foreground: 'rgb(var(--on-warn-rgb) / <alpha-value>)',
          ink: 'rgb(var(--warn-ink-rgb) / <alpha-value>)',
        },
        info: {
          DEFAULT: 'rgb(var(--info-rgb) / <alpha-value>)',
          ink: 'rgb(var(--info-ink-rgb) / <alpha-value>)',
        },
        violet: {
          DEFAULT: 'rgb(var(--violet-rgb) / <alpha-value>)',
          ink: 'rgb(var(--violet-ink-rgb) / <alpha-value>)',
        },
        // transition aliases so any lingering shadcn/base classes resolve sanely
        border: 'var(--line)',
        input: 'var(--line)',
        ring: 'var(--focus)',
        background: 'rgb(var(--bg-rgb) / <alpha-value>)',
        foreground: 'rgb(var(--fg-rgb) / <alpha-value>)',
        card: 'rgb(var(--panel-rgb) / <alpha-value>)',
        muted: {
          DEFAULT: 'rgb(var(--panel-2-rgb) / <alpha-value>)',
          foreground: 'rgb(var(--fg-dim-rgb) / <alpha-value>)',
        },
        primary: {
          DEFAULT: 'rgb(var(--accent-rgb) / <alpha-value>)',
          foreground: 'rgb(var(--on-accent-rgb) / <alpha-value>)',
        },
        destructive: {
          DEFAULT: 'rgb(var(--danger-rgb) / <alpha-value>)',
          foreground: 'rgb(var(--on-accent-rgb) / <alpha-value>)',
        },
      },
      fontFamily: {
        sans: ['var(--font-ui)'],
        mono: ['var(--font-code)'],
      },
      borderRadius: { sm: 'var(--r1)', DEFAULT: '6px', md: 'var(--r2)', lg: '10px', xl: '12px' },
      boxShadow: {
        ring: '0 0 0 3px color-mix(in oklab, var(--accent) 30%, transparent)',
        panel: '0 12px 40px -12px rgba(0,0,0,.5)',
      },
      keyframes: {
        'accordion-down': { from: { height: 0 }, to: { height: 'var(--radix-accordion-content-height)' } },
        'accordion-up': { from: { height: 'var(--radix-accordion-content-height)' }, to: { height: 0 } },
      },
      animation: {
        'accordion-down': 'accordion-down 0.2s ease-out',
        'accordion-up': 'accordion-up 0.2s ease-out',
      },
    },
  },
  plugins: [
    // Tailwind turns off its max-* screen variants when any screen is a raw
    // query (side above), so max-sm:/max-md:/max-lg: classes compiled to
    // nothing. Bring them back as plain below-the-breakpoint queries.
    ({ addVariant }) => {
      addVariant('max-sm', '@media not all and (min-width: 640px)');
      addVariant('max-md', '@media not all and (min-width: 768px)');
      addVariant('max-lg', '@media not all and (min-width: 1024px)');
    },
  ],
}
