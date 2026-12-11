import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import AcpInteractionCard from './AcpInteractionCard.vue'
import type { AcpInteraction } from '../lib/acpConversation'

function interaction(kind: string, payload: Record<string, unknown>): AcpInteraction {
  return { id: 'request', binding_id: 'binding', runtime_epoch: 1, revision: 1,
    kind, state: 'pending', payload }
}

describe('ACP interaction card', () => {
  it('sends the offered permission option in ACP response shape', async () => {
    const wrapper = mount(AcpInteractionCard, { props: { interaction: interaction(
      'session/request_permission', { options: [
        { optionId: 'allow-once', name: 'Allow once', kind: 'allow_once' },
      ] },
    ) } })
    await wrapper.find('.interaction-actions button').trigger('click')
    expect(wrapper.emitted('answer')?.[0]?.[0]).toEqual({
      outcome: { outcome: 'selected', optionId: 'allow-once' },
    })
  })

  it('submits selected Cursor question options', async () => {
    const wrapper = mount(AcpInteractionCard, { props: { interaction: interaction(
      'cursor/ask_question', { questions: [{ id: 'q', question: 'Choose one',
        allowMultiple: false, options: [{ id: 'a', label: 'A' }] }] },
    ) } })
    await wrapper.find('input[type="radio"]').trigger('change')
    await wrapper.find('.interaction-actions button').trigger('click')
    expect(wrapper.emitted('answer')?.[0]?.[0]).toEqual({
      outcome: { outcome: 'answered', answers: [
        { questionId: 'q', selectedOptionIds: ['a'] },
      ] },
    })
  })

  it('requires JSON object form content before submitting', async () => {
    const wrapper = mount(AcpInteractionCard, { props: { interaction: interaction(
      'elicitation/create', { message: 'Enter fields', requestedSchema: { type: 'object' } },
    ) } })
    await wrapper.find('textarea').setValue('[]')
    await wrapper.find('.interaction-actions button').trigger('click')
    expect(wrapper.emitted('answer')).toBeUndefined()
    expect(wrapper.text()).toContain('Form data must be a JSON object')
    await wrapper.find('textarea').setValue('{"name":"Ada"}')
    await wrapper.find('.interaction-actions button').trigger('click')
    expect(wrapper.emitted('answer')?.[0]?.[0]).toEqual({
      action: 'accept', content: { name: 'Ada' },
    })
  })
})
