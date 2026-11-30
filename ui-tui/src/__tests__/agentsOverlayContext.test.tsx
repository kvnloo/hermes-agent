import { PassThrough } from 'node:stream'

import { renderSync } from '@hermes/ink'
import { stripAnsi } from '@hermes/shared/ansi'
import React from 'react'
import { afterEach, describe, expect, it } from 'vitest'

import { GatewayProvider } from '../app/gatewayContext.js'
import type { AppLayoutProps, OverlayState } from '../app/interfaces.js'
import { patchOverlayState, resetOverlayState } from '../app/overlayStore.js'
import { patchUiState, resetUiState } from '../app/uiStore.js'
import { AppLayout } from '../components/appLayout.js'
import type { GatewayClient } from '../gatewayClient.js'
import {
  AGENTS_OVERLAY_MIN_COLS,
  AGENTS_OVERLAY_MIN_ROWS,
  agentsOverlayHeight,
  overlayLayoutDecision
} from '../lib/overlayLayoutDecision.js'
import { DEFAULT_VOICE_RECORD_KEY } from '../lib/platform.js'
import { DEFAULT_THEME } from '../theme.js'

describe('overlayLayoutDecision', () => {
  it('chooses card vs full from rows / cols / expanded', () => {
    const table: Array<[number, number, boolean, 'full' | 'overlay']> = [
      [24, 80, false, 'overlay'],
      [40, 120, false, 'overlay'],
      [80, 80, false, 'overlay'],
      [23, 80, false, 'full'],
      [24, 39, false, 'full'],
      [12, 40, false, 'full'],
      [40, 80, true, 'full'],
      [24, 80, true, 'full'],
      [AGENTS_OVERLAY_MIN_ROWS, AGENTS_OVERLAY_MIN_COLS, false, 'overlay']
    ]

    for (const [rows, cols, expanded, want] of table) {
      expect(overlayLayoutDecision(rows, cols, expanded)).toBe(want)
    }
  })

  it('sizes the card to about 40% of the rows while reserving parent rows', () => {
    expect(agentsOverlayHeight(24)).toBe(10)
    expect(agentsOverlayHeight(40)).toBe(16)
    expect(agentsOverlayHeight(100)).toBe(40)
  })
})

// The real AppLayout with one assistant line in the transcript. The marker is on
// screen only while the conversation behind the roster is still mounted.
const MARKER = 'PARENT_TRANSCRIPT_MARKER'
const message = { role: 'assistant' as const, text: MARKER }

const gatewayStub = {
  gw: { request: () => new Promise<never>(() => {}), send: () => {} } as unknown as GatewayClient,
  rpc: (() => new Promise<never>(() => {})) as never
}

const layoutProps = (cols: number): AppLayoutProps => ({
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
    empty: true,
    handleTextPaste: () => null,
    input: '',
    inputBuf: [],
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
    historyItems: [message],
    scrollRef: { current: null },
    virtualHistory: { bottomSpacer: 0, end: 1, measureRef: () => () => {}, offsets: [0], start: 0, topSpacer: 0 },
    virtualRows: [{ index: 0, key: 'm0', msg: message }]
  }
})

// `useStdout` hands components `process.stdout`, so that is the terminal the
// layout reads its size from.
const realSize = { columns: process.stdout.columns, rows: process.stdout.rows }

const setTerminalSize = (cols: number | undefined, rows: number | undefined) => {
  Object.defineProperty(process.stdout, 'columns', { configurable: true, value: cols })
  Object.defineProperty(process.stdout, 'rows', { configurable: true, value: rows })
}

const paint = (cols: number, rows: number, overlay: Partial<OverlayState>) => {
  setTerminalSize(cols, rows)
  patchUiState({ sessionTitle: 'test', sid: 'sid-1', status: 'ready' })
  patchOverlayState(overlay)

  const stdout = Object.assign(new PassThrough(), { columns: cols, isTTY: false, rows })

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
      <AppLayout {...layoutProps(cols)} />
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

  return frame
}

afterEach(() => {
  setTerminalSize(realSize.columns, realSize.rows)
  resetOverlayState()
  resetUiState()
})

describe('agents overlay keeps the conversation on screen', () => {
  it('opens as a card over the live conversation on a normal terminal', () => {
    const frame = paint(100, 40, { agents: true })

    expect(frame).toContain('Spawn tree')
    expect(frame).toContain(MARKER)
  })

  it('offers F for full height in the card, and not once it is full height', () => {
    // The footer truncates at the card's width, so look at a terminal wide enough to show it.
    expect(paint(150, 40, { agents: true })).toContain(' · F full')
    expect(paint(150, 20, { agents: true })).not.toContain(' · F full')
  })

  it('falls back to the full-height roster on a short terminal', () => {
    const frame = paint(100, 20, { agents: true })

    expect(frame).toContain('Spawn tree')
    expect(frame).not.toContain(MARKER)
  })

  it('shows the full-height roster after an explicit expand', () => {
    const frame = paint(100, 40, { agents: true, agentsExpanded: true })

    expect(frame).toContain('Spawn tree')
    expect(frame).not.toContain(MARKER)
  })

  it('leaves the conversation alone when the roster is closed', () => {
    const frame = paint(100, 40, { agents: false })

    expect(frame).not.toContain('Spawn tree')
    expect(frame).toContain(MARKER)
  })

  it.each([40, 80, 120])('renders the card at %i columns', cols => {
    const frame = paint(cols, 40, { agents: true })

    expect(frame).toContain('Spawn tree')
  })
})
