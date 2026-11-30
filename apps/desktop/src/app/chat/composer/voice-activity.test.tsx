import { act, cleanup, render, screen } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { registry } from '@/contrib/registry'
import { I18nProvider } from '@/i18n'
import { ORB_RENDERER_AREA } from '@/lib/orb-renderers'
import { $voicePlayback } from '@/store/voice-playback'

import { VoiceActivity, VoicePlaybackActivity } from './voice-activity'

afterEach(cleanup)

describe('VoiceActivity accessibility', () => {
  it('keeps the dictation timer visible without announcing every tick', () => {
    render(
      <I18nProvider configClient={null} initialLocale="en">
        <VoiceActivity state={{ elapsedSeconds: 65, levelStore: atom(0.5), status: 'recording' }} />
      </I18nProvider>
    )

    const status = screen.getByRole('status')
    const timer = screen.getByText('1:05')

    expect(status.getAttribute('aria-live')).toBe('polite')
    expect(status.textContent).toContain('Dictating')
    expect(status.textContent).toContain('1:05')
    expect(timer.getAttribute('aria-hidden')).toBe('true')
  })
})

it('forwards media analyser samples to a speaking orb, then resets and stops sampling', () => {
  const initial = $voicePlayback.get()
  const setLevel = vi.fn()
  const mount = vi.fn(() => ({ destroy: vi.fn(), setLevel, setState: vi.fn() }))
  const dispose = registry.register({
    area: ORB_RENDERER_AREA,
    data: { mount },
    id: 'test:playback',
    source: 'plugin:test'
  })
  const audio = new Audio()
  Object.defineProperty(audio, 'paused', { value: false })
  let sample = 64
  const getByteFrequencyData = vi.fn((bins: Uint8Array) => bins.fill(sample))
  const analyser = { connect: vi.fn(), frequencyBinCount: 256, getByteFrequencyData }
  const createMediaElementSource = vi.fn(() => ({ connect: vi.fn() }))
  vi.stubGlobal('AudioContext', class {
    createAnalyser = () => analyser
    createMediaElementSource = createMediaElementSource
    resume = async () => undefined
  })
  const canvas = vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
  let frame: FrameRequestCallback | undefined
  const request = vi.spyOn(window, 'requestAnimationFrame').mockImplementation(callback => {
    frame = callback
    return 42
  })
  const cancel = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => undefined)
  try {
    $voicePlayback.set({ ...initial, audioElement: audio, source: 'voice-conversation', status: 'speaking' })
    render(
      <I18nProvider configClient={null} initialLocale="en">
        <VoicePlaybackActivity />
      </I18nProvider>
    )
    expect(setLevel).toHaveBeenLastCalledWith(Math.sqrt(64 / 255))
    sample = 255
    act(() => frame?.(0))
    expect(setLevel).toHaveBeenLastCalledWith(1)
    expect(mount).toHaveBeenCalledTimes(1)
    expect(createMediaElementSource).toHaveBeenCalledExactlyOnceWith(audio)

    // Keep the slot mounted to observe reset, as with a streamed sentence gap.
    act(() => $voicePlayback.set({ ...$voicePlayback.get(), audioElement: null }))
    expect(setLevel).toHaveBeenLastCalledWith(0)
    expect(cancel).toHaveBeenCalledWith(42)
  } finally {
    cleanup()
    dispose()
    $voicePlayback.set(initial)
    vi.unstubAllGlobals()
    canvas.mockRestore()
    request.mockRestore()
    cancel.mockRestore()
  }
})
