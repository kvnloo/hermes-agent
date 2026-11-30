import { mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'

import { setupMockBackend, waitForAppReady } from './fixtures'
import { expect, test } from './test'

// Real PCM fixture: silence, quiet tone, louder tone, silence, loud tail.
// Keeping provider output deterministic lets this run without an API key.
const sampleRate = 24_000
const duration = 7
const pcm = Buffer.alloc(sampleRate * duration * 2)
for (let i = 0; i < pcm.length / 2; i++) {
  const t = i / sampleRate
  const amp = t < 0.5 || (t >= 2.2 && t < 3.6) ? 0 : t < 1.3 ? 0.015 : 0.45
  pcm.writeInt16LE(Math.round(32_767 * amp * Math.sin(2 * Math.PI * 440 * t)), i * 2)
}

const PLUGIN = `
import { ORB_RENDERER_AREA } from '@hermes/plugin-sdk'
export default {
  id: 'orb-playback-fixture',
  register(ctx) {
    document.documentElement.dataset.orbPlaybackFixture = 'loaded'
    ctx.register({ area: ORB_RENDERER_AREA, id: 'meter', data: {
      mount(el, init) {
        let state = init.state
        const orb = document.createElement('i')
        orb.style.cssText = 'display:block;width:100%;height:100%;border-radius:50%;background:currentColor'
        el.append(orb)
        return {
          destroy() {},
          setState(next) { state = next },
          setLevel(level) {
            orb.style.transform = 'scale(' + (0.35 + 0.65 * level) + ')'
            if (state !== 'speaking') return
            const samples = JSON.parse(el.dataset.fixtureLevels || '[]')
            samples.push(level)
            el.dataset.fixtureLevels = JSON.stringify(samples)
          }
        }
      }
    } })
  }
}
`

test('Desktop Read aloud drives the registered orb from streamed PCM bytes', async ({}, testInfo) => {
  test.setTimeout(240_000)
  const fixture = await setupMockBackend()
  try {
    const { page, sandbox } = fixture
    const plugin = path.join(sandbox.hermesHome, 'desktop-plugins', 'orb-playback-fixture')
    mkdirSync(plugin, { recursive: true })
    writeFileSync(path.join(plugin, 'plugin.js'), PLUGIN)
    let served = 0
    await page.routeWebSocket(/\/api\/audio\/speak-stream(?:\?|$)/, socket => {
      socket.onMessage(frame => {
        if (typeof frame !== 'string' || !JSON.parse(frame).done) return
        socket.send(JSON.stringify({ type: 'start', sample_rate: sampleRate, channels: 1 }))
        // Match the gateway's binary frames rather than injecting orb samples.
        for (let offset = 0; offset < pcm.length; offset += sampleRate / 5) {
          socket.send(pcm.subarray(offset, offset + sampleRate / 5))
        }
        served += pcm.length
        socket.send(JSON.stringify({ type: 'end' }))
      })
    })
    await waitForAppReady(fixture, 120_000)
    await expect(page.locator('html')).toHaveAttribute('data-orb-playback-fixture', 'loaded', { timeout: 15_000 })
    const composer = page.locator('[contenteditable="true"]').first()
    await composer.fill('Orb playback fixture: give me a short reply.')
    await composer.press('Enter')
    const reply = page.getByText('Hello from the mock inference server', { exact: false }).last()
    await reply.hover({ timeout: 30_000 })
    await page.getByRole('button', { name: /^Read aloud/ }).last().click()

    const speaking = page.locator('[data-orb="orb-playback-fixture:meter"][data-state="speaking"]')
    await expect(speaking).toBeVisible({ timeout: 10_000 })
    expect(served).toBe(pcm.length)
    const samples = async (): Promise<number[]> => JSON.parse((await speaking.getAttribute('data-fixture-levels')) ?? '[]')
    await expect.poll(async () => (await samples()).some(level => level > 0.5)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath('speaking-pcm.png') })
    // The same renderer must see real silence after loud audio, then the loud tail.
    await expect.poll(async () => {
      const trace = await samples()
      const loud = trace.findIndex(level => level > 0.5)
      const quiet = trace.findIndex((level, i) => i > loud && level === 0)
      return loud >= 0 && quiet > loud && trace.slice(quiet + 1).some(level => level > 0.5)
    }).toBe(true)
    const trace = await samples()
    expect(trace.every(level => Number.isFinite(level) && level >= 0 && level <= 1)).toBe(true)
    await testInfo.attach('PCM level trace', { body: JSON.stringify({ served, trace }), contentType: 'application/json' })
    await page.getByRole('button', { name: 'Stop', exact: true }).last().click()
    await expect(speaking).toHaveCount(0)
  } finally {
    await fixture.cleanup()
  }
})
