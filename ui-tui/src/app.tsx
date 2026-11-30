import { useStdout } from '@hermes/ink'
import { useStore } from '@nanostores/react'

import { GatewayProvider } from './app/gatewayContext.js'
import { $uiState } from './app/uiStore.js'
import { useMainApp } from './app/useMainApp.js'
import { useProgramResume } from './app/useProgramResume.js'
import { useProgramStatus } from './app/useProgramStatus.js'
import { AppLayout } from './components/appLayout.js'
import type { GatewayClient } from './gatewayClient.js'
import { GlyphProvider } from './lib/glyphs.js'

export function App({ gw }: { gw: GatewayClient }) {
  const { appActions, appComposer, appProgress, appStatus, appTranscript, gateway } = useMainApp(gw)
  const { glyphPreset, mouseTracking } = useStore($uiState)
  const { stdout } = useStdout()

  useProgramStatus(stdout)
  useProgramResume(stdout)

  return (
    <GatewayProvider value={gateway}>
      <GlyphProvider preset={glyphPreset}>
        <AppLayout
          actions={appActions}
          composer={appComposer}
          mouseTracking={mouseTracking}
          progress={appProgress}
          status={appStatus}
          transcript={appTranscript}
        />
      </GlyphProvider>
    </GatewayProvider>
  )
}
