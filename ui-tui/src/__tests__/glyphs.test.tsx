import { PassThrough } from 'stream'

import { renderSync } from '@hermes/ink'
import { stripAnsi } from '@hermes/shared/ansi'
import React from 'react'
import { describe, expect, it } from 'vitest'

import { ToolTrail } from '../components/thinking.js'
import { type GlyphPreset, GlyphProvider, glyphsForPreset } from '../lib/glyphs.js'
import { DEFAULT_THEME } from '../theme.js'

const renderTrail = (preset?: GlyphPreset): string => {
  const stdout = new PassThrough()
  const stdin = new PassThrough()
  const stderr = new PassThrough()
  let output = ''

  Object.assign(stdout, { columns: 80, isTTY: false, rows: 20 })
  Object.assign(stdin, { isTTY: false })
  Object.assign(stderr, { isTTY: false })
  stdout.on('data', chunk => {
    output += chunk.toString()
  })

  const trail = (
    <ToolTrail
      activity={[{ id: 1, text: 'broke', tone: 'error' }]}
      detailsMode="expanded"
      sections={{ tools: 'expanded' }}
      t={DEFAULT_THEME}
      trail={['Read File("src/a.ts") ✓']}
    />
  )

  const instance = renderSync(preset ? <GlyphProvider preset={preset}>{trail}</GlyphProvider> : trail, {
    patchConsole: false,
    stderr: stderr as NodeJS.WriteStream,
    stdin: stdin as NodeJS.ReadStream,
    stdout: stdout as NodeJS.WriteStream
  })

  const printable = stripAnsi(output)

  instance.unmount()
  instance.cleanup()

  return printable
}

describe('glyph presets', () => {
  it('guarantees ASCII chrome contains no non-ASCII code points', () => {
    const chrome = Object.values(glyphsForPreset('ascii')).join('')

    expect([...chrome].every(ch => ch.codePointAt(0)! <= 0x7f)).toBe(true)
  })

  it('keeps unicode as the portable box-drawing baseline', () => {
    const g = glyphsForPreset('unicode')

    expect(g.disclosureClosed).toBe('▸ ')
    expect(g.treeMid).toBe('├─ ')
    expect(g.toolBullet).toBe('● ')
  })

  it('draws nerd disclosure and status markers from the Font Awesome private-use range', () => {
    const g = glyphsForPreset('nerd')

    for (const ch of [
      g.disclosureClosed.trim(),
      g.disclosureOpen.trim(),
      g.error,
      g.success,
      g.warn,
      g.toolBullet.trim()
    ]) {
      const cp = ch.codePointAt(0)!

      expect(cp).toBeGreaterThanOrEqual(0xf000)
      expect(cp).toBeLessThanOrEqual(0xf8ff)
    }
  })

  it('re-renders core tool-tree chrome under the ASCII provider', () => {
    const printable = renderTrail('ascii')

    expect(printable).toContain('v Tool calls')
    expect(printable).toContain('* Read File("src/a.ts")')
    expect(printable).not.toMatch(/[▸▾├└│●✗✓]/)
  })

  it('renders the unicode tree without a provider (default)', () => {
    const printable = renderTrail()

    expect(printable).toContain('▾ Tool calls')
    expect(printable).toContain('● Read File("src/a.ts")')
  })
})
