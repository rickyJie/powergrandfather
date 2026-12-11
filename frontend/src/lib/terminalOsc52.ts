/** Decode an OSC 52 clipboard write. Clipboard queries are never answered. */
export function decodeOsc52Copy(data: string): string | null {
  const separator = data.indexOf(';')
  if (separator < 0) return null
  const target = data.slice(0, separator)
  const encoded = data.slice(separator + 1)
  if (!/^(?:|[cps0-7]+)$/.test(target) || !encoded || encoded === '?') return null
  // Limit untrusted PTY output before allocating decoded bytes.
  if (encoded.length > 1_400_000) return null
  try {
    const binary = atob(encoded)
    const bytes = Uint8Array.from(binary, char => char.charCodeAt(0))
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes) || null
  } catch {
    return null
  }
}
