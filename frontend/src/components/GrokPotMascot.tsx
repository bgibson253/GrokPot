/** Shared, decorative brand artwork; adjacent text supplies the accessible name. */
export function GrokPotMascot({ size = 32 }: { size?: number }) {
  return <img className="grokpot-mascot" src="/grokpot-mascot.svg" width={size} height={size} alt="" aria-hidden="true" draggable={false} />
}
