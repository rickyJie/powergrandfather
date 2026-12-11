import { describe, expect, it } from 'vitest'
import { decodeOsc52Copy } from './terminalOsc52'

describe('OSC 52 clipboard writes', () => {
  it('decodes UTF-8 text sent by a terminal program', () => {
    expect(decodeOsc52Copy('c;5aSN5Yi25oiQ5Yqf')).toBe('复制成功')
  })

  it('ignores clipboard reads, malformed data and oversized writes', () => {
    expect(decodeOsc52Copy('c;?')).toBeNull()
    expect(decodeOsc52Copy('c;not-base64!')).toBeNull()
    expect(decodeOsc52Copy('c;' + 'A'.repeat(1_400_001))).toBeNull()
  })
})
