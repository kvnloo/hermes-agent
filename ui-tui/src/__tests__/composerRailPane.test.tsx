import { PassThrough } from 'stream'

import { renderSync } from '@hermes/ink'
import { stripAnsi } from '@hermes/shared/ansi'
import React from 'react'
import { afterEach, describe, expect, it } from 'vitest'

import { GatewayProvider } from '../app/gatewayContext.js'
import type { AppLayoutProps } from '../app/interfaces.js'
import { resetOverlayState } from '../app/overlayStore.js'
import { patchUiState, resetUiState } from '../app/uiStore.js'
import { AppLayout } from '../components/appLayout.js'
import type { GatewayClient } from '../gatewayClient.js'
import { DEFAULT_VOICE_RECORD_KEY } from '../lib/platform.js'
import { DEFAULT_THEME } from '../theme.js'

// The real AppLayout (prompt, TextInput, composer pane), not a stand-in: the
// live draft sits inside a one-column rail and nothing else does.
const gatewayStub = {
  gw: { request: () => new Promise<never>(() => {}), send: () => {} } as unknown as GatewayClient,
  rpc: (() => new Promise<never>(() => {})) as never
}

const layoutProps = (cols: number, input: string, inputBuf: string[]): AppLayoutProps => ({
  actions: {
    activateLiveSession: () => {},
    answerApproval: () => {},
    answerSecret: () => {},
    answerSudo: () => {},
    cancelClarify: () => {},
    clearSelection: () => {},
    closeLiveSession: () => Promise.resolve(null),
    newLiveSession: () => {},
    newPromptSession: () => {},
    onModelSelect: () => {},
    resumeById: () => {},
    setStickyPrompt: () => {}
  },
  composer: {
    cols,
    compIdx: 0,
    completions: [],
    empty: input.length === 0 && inputBuf.length === 0,
    handleTextPaste: () => null,
    input,
    inputBuf,
    pagerPageSize: 10,
    queueEditIdx: null,
    queuedDisplay: [],
    submit: () => {},
    updateInput: () => {},
    voiceRecordKey: DEFAULT_VOICE_RECORD_KEY
  },
  mouseTracking: 'off',
  progress: { showProgressArea: false },
  status: {
    cwdLabel: '~/repo',
    goodVibesTick: 0,
    lastTurnEndedAt: null,
    sessionStartedAt: 1_800_000_000_000,
    sessionTitle: '',
    showStickyPrompt: false,
    statusColor: DEFAULT_THEME.color.ok,
    stickyPrompt: '',
    turnStartedAt: null,
    voiceLabel: ''
  },
  transcript: {
    historyItems: [],
    scrollRef: { current: null },
    virtualHistory: { bottomSpacer: 0, end: 0, measureRef: () => () => {}, offsets: [], start: 0, topSpacer: 0 },
    virtualRows: []
  }
})

const paint = (cols: number, input: string, inputBuf: string[] = []) => {
  patchUiState({ sessionTitle: 'test', sid: 'sid-1', status: 'ready' })

  const stdout = Object.assign(new PassThrough(), { columns: cols, isTTY: false, rows: 24 })

  const stdin = Object.assign(new PassThrough(), {
    isTTY: true,
    ref: () => {},
    setRawMode: () => {},
    unref: () => {}
  })

  let output = ''
  stdout.on('data', chunk => {
    output += chunk.toString()
  })

  const instance = renderSync(
    <GatewayProvider value={gatewayStub}>
      <AppLayout {...layoutProps(cols, input, inputBuf)} />
    </GatewayProvider>,
    {
      patchConsole: false,
      stderr: new PassThrough() as unknown as NodeJS.WriteStream,
      stdin: stdin as unknown as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream
    }
  )

  const frame = stripAnsi(output).replace(/\r/g, '')
  instance.unmount()
  instance.cleanup()

  // Ink repaints into the stream; the unique painted lines are what a user saw.
  return [...new Set(frame.split('\n'))]
}

afterEach(() => {
  resetOverlayState()
  resetUiState()
})

describe.each([40, 80, 120])('composer draft rail at %i columns', cols => {
  it('puts the one-line draft inside the rail without adding a row', () => {
    const lines = paint(cols, 'hello draft')
    const draft = lines.filter(line => line.includes('hello draft'))

    expect(draft).toHaveLength(1)
    expect(draft[0]!.trimStart().startsWith('│')).toBe(true)
  })

  it('carries every multiline draft row (earlier lines and the live row) in one rail column', () => {
    const lines = paint(cols, 'live row', ['first row', 'second row'])
    const rows = lines.filter(line => /first row|second row|live row/.test(line))

    expect(rows).toHaveLength(3)
    expect(rows.every(line => line.trimStart().startsWith('│'))).toBe(true)
    expect(new Set(rows.map(line => line.indexOf('│'))).size).toBe(1)
  })

  it('keeps everything outside the draft out of the rail', () => {
    const lines = paint(cols, 'hello draft')
    const outside = lines.filter(line => line.trim().length > 0 && !line.includes('hello draft'))

    expect(outside.length).toBeGreaterThan(0)
    expect(outside.some(line => line.trimStart().startsWith('│'))).toBe(false)
  })
})
