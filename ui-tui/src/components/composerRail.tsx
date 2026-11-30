import { Box } from '@hermes/ink'
import type { ReactNode } from 'react'

export const COMPOSER_RAIL_WIDTH = 1

/** Columns left for the draft once the one-column rail is spent. */
export const composerRailContentColumns = (totalColumns: number): number =>
  Math.max(1, Math.floor(totalColumns) - COMPOSER_RAIL_WIDTH)

/**
 * A one-column left rail around the live draft: it reads as its own region
 * (apart from the transcript above and the status rule below) for exactly one
 * column and zero extra rows. No top/bottom/right border.
 */
export function ComposerRail({ children, color, width }: { children: ReactNode; color: string; width: number }) {
  return (
    <Box
      borderBottom={false}
      borderColor={color}
      borderLeft
      borderRight={false}
      borderStyle="single"
      borderTop={false}
      flexDirection="column"
      width={Math.max(1, width)}
    >
      {children}
    </Box>
  )
}
