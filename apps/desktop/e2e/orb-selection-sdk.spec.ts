import { mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'

import { setupMockBackend, waitForAppReady } from './fixtures'
import { expect, test } from './test'

// A disk plugin, not a test import of the SDK source. This exercises the
// generated blob module and the same named imports as a real picker.
const PLUGIN = `
import { $activeOrbId, DEFAULT_ORB_ID, setActiveOrb } from '@hermes/plugin-sdk'
export default {
  id: 'orb-selection-fixture',
  register() {
    const { dataset } = document.documentElement
    dataset.orbSelectionReadOnly = String(!('set' in $activeOrbId))
    const unsubscribe = $activeOrbId.subscribe(id => {
      dataset.orbSelection = id ?? 'automatic'
    })
    window.addEventListener('orb-selection-fixture-choose', choose)
    function choose() {
      setActiveOrb(DEFAULT_ORB_ID)
      dataset.orbSelectionGet = $activeOrbId.get()
    }
    return () => {
      unsubscribe()
      window.removeEventListener('orb-selection-fixture-choose', choose)
    }
  }
}
`

test('the disk plugin SDK follows Desktop’s persisted orb selection without exposing a setter', async () => {
  test.setTimeout(180_000)
  const fixture = await setupMockBackend()
  try {
    const { page, sandbox } = fixture
    const plugin = path.join(sandbox.hermesHome, 'desktop-plugins', 'orb-selection-fixture')
    mkdirSync(plugin, { recursive: true })
    writeFileSync(path.join(plugin, 'plugin.js'), PLUGIN)
    await waitForAppReady(fixture, 120_000)

    const root = page.locator('html')
    await expect(root).toHaveAttribute('data-orb-selection-read-only', 'true', { timeout: 15_000 })
    await expect(root).toHaveAttribute('data-orb-selection', 'automatic')
    await page.evaluate(() => window.dispatchEvent(new Event('orb-selection-fixture-choose')))
    await expect(root).toHaveAttribute('data-orb-selection', 'default')
    await expect(root).toHaveAttribute('data-orb-selection-get', 'default')
    expect(await page.evaluate(() => localStorage.getItem('hermes.desktop.orb'))).toBe('default')

    await page.reload()
    await expect(root).toHaveAttribute('data-orb-selection', 'default', { timeout: 30_000 })
  } finally {
    await fixture.cleanup()
  }
})
