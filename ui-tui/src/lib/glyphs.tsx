import { createContext, type ReactNode, useContext } from 'react'

/**
 * Terminal chrome glyph tiers (`display.tui_glyph_preset`):
 *   - `unicode` — portable box-drawing / geometric symbols (default)
 *   - `nerd`    — Nerd Font / Font Awesome disclosure + status markers
 *   - `ascii`   — guaranteed 7-bit chrome for fonts or terminals without Unicode
 *
 * Independent of `display.tui_status_indicator`: the preset picks symbols, the
 * indicator style picks the busy animation.
 */
export const GLYPH_PRESETS = ['nerd', 'unicode', 'ascii'] as const
export type GlyphPreset = (typeof GLYPH_PRESETS)[number]
export const DEFAULT_GLYPH_PRESET: GlyphPreset = 'unicode'

export interface ChromeGlyphs {
  disclosureClosed: string
  disclosureOpen: string
  error: string
  info: string
  skipped: string
  success: string
  toolBullet: string
  treeLast: string
  treeMid: string
  treePipe: string
  warn: string
}

const UNICODE: ChromeGlyphs = {
  disclosureClosed: '▸ ',
  disclosureOpen: '▾ ',
  error: '✗',
  info: '·',
  skipped: '○',
  success: '✓',
  toolBullet: '● ',
  treeLast: '└─ ',
  treeMid: '├─ ',
  treePipe: '│ ',
  warn: '!'
}

// Font Awesome codepoints in the Nerd Font private-use range, written as
// escapes so the source stays readable and survives editors that drop PUA.
const NERD: ChromeGlyphs = {
  disclosureClosed: '\uf054 ', // chevron-right
  disclosureOpen: '\uf078 ', // chevron-down
  error: '\uf057', // times-circle
  info: '\uf05a', // info-circle
  skipped: '\uf05e', // ban
  success: '\uf058', // check-circle
  toolBullet: '\uf111 ', // circle
  treeLast: '└─ ',
  treeMid: '├─ ',
  treePipe: '│ ',
  warn: '\uf071' // warning
}

const ASCII: ChromeGlyphs = {
  disclosureClosed: '> ',
  disclosureOpen: 'v ',
  error: '[x]',
  info: '.',
  skipped: '-',
  success: '[ok]',
  toolBullet: '* ',
  treeLast: '\\- ',
  treeMid: '+- ',
  treePipe: '| ',
  warn: '!'
}

const BY_PRESET: Readonly<Record<GlyphPreset, ChromeGlyphs>> = {
  ascii: ASCII,
  nerd: NERD,
  unicode: UNICODE
}

export const glyphsForPreset = (preset: GlyphPreset): ChromeGlyphs => BY_PRESET[preset]

const GlyphContext = createContext<ChromeGlyphs>(UNICODE)

export function GlyphProvider({ children, preset }: { children: ReactNode; preset: GlyphPreset }) {
  return <GlyphContext.Provider value={glyphsForPreset(preset)}>{children}</GlyphContext.Provider>
}

export const useChromeGlyphs = (): ChromeGlyphs => useContext(GlyphContext)
