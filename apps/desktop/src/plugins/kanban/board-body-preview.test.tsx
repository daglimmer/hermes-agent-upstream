import { type PluginRestOptions, queryClient } from '@hermes/plugin-sdk'
import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

// Test harness supplies the host's locale registration, as plugin loading does.
import { registerPluginLocales } from '@/i18n/plugin-i18n'
import { clearNotifications } from '@/store/notifications'

import { $boardSlug, bindApi } from './api'
import { KanbanBoardPage } from './board'
import { en, KANBAN_LOCALES } from './i18n'

// The board list carries only the start of a long text. These tests hold the
// two ways that could go wrong: saving a preview over the text, and a search
// (its own cached form of the board) that no longer follows the live board.
const WHOLE = `${'The start of a long text. '.repeat(20)}needle`

let cards: { body: string; id: string; status: string; title: string }[]
let frame: (data: unknown) => void
let patchAnswer: () => Promise<unknown>
let disposeApi: () => void
let disposeLocales: () => void

const boardAnswer = (full: boolean) => ({
  assignees: [],
  columns: ['todo', 'ready'].map(name => ({
    name,
    tasks: cards
      .filter(card => card.status === name)
      .map(card => ({ ...card, body: full ? card.body : card.body.slice(0, 200) }))
  })),
  latest_event_id: 1,
  tenants: []
})

const rest = vi.fn(async (path: string, options?: PluginRestOptions): Promise<unknown> => {
  if (options?.method === 'PATCH') {
    return patchAnswer()
  }

  if (path.startsWith('/board?')) {
    return boardAnswer(path.includes('body=full'))
  }

  if (path.startsWith('/tasks/t_1?')) {
    return { attachments: [], comments: [], events: [], links: { children: [], parents: [] }, runs: [], task: cards[0] }
  }

  if (path.startsWith('/tasks/t_1/log')) {
    return { content: '', exists: false, size_bytes: 0, truncated: false }
  }

  return { boards: [], current: 'ops', default_assignee: '', profiles: [] }
})

const boardReads = (full: boolean) =>
  rest.mock.calls.filter(([path]) => path.startsWith('/board?') && path.includes('body=full') === full).length

beforeEach(() => {
  cards = [{ body: WHOLE, id: 't_1', status: 'todo', title: 'First card' }]
  patchAnswer = async () => ({ ok: true })
  disposeLocales = registerPluginLocales('kanban', KANBAN_LOCALES)
  disposeApi = bindApi(
    async <T,>(path: string, options?: PluginRestOptions) => (await rest(path, options)) as T,
    {
      get: <T,>(key: string, fallback: T) => (key === 'boardSlug' ? ('ops' as T) : fallback),
      remove: vi.fn(),
      set: vi.fn()
    },
    (_path, onData) => {
      frame = onData

      return () => undefined
    }
  )
  $boardSlug.set('ops')
  render(
    <QueryClientProvider client={queryClient}>
      <KanbanBoardPage />
    </QueryClientProvider>
  )
})

afterEach(() => {
  cleanup()
  disposeApi()
  disposeLocales()
  queryClient.clear()
  clearNotifications()
  $boardSlug.set('')
  vi.clearAllMocks()
})

const type = (value: string) => fireEvent.change(screen.getByPlaceholderText(en.filterCards), { target: { value } })

async function moveToReady() {
  fireEvent.contextMenu(await screen.findByText('First card'))
  fireEvent.click(await screen.findByText(en.moveTo(en.col.ready.label)))
}

const laneOf = (key: readonly unknown[]) =>
  queryClient
    .getQueryData<ReturnType<typeof boardAnswer>>(['kanban', 'board', 'local', 'ops', false, ...key])
    ?.columns.find(column => column.tasks.length > 0)?.name

it('editing a card opened from a list of previews saves the whole text', async () => {
  fireEvent.click(await screen.findByText('First card'))
  fireEvent.click(await screen.findByRole('button', { name: en.editDescription }))
  const box = screen.getByDisplayValue((value: string) => value.startsWith('The start')) as HTMLTextAreaElement
  expect(box.value).toBe(WHOLE)
  fireEvent.change(box, { target: { value: `${box.value} and more` } })
  fireEvent.click(screen.getByRole('button', { name: en.save }))
  await waitFor(() =>
    expect(rest).toHaveBeenCalledWith(
      '/tasks/t_1?board=ops',
      expect.objectContaining({ body: { body: `${WHOLE} and more` }, method: 'PATCH' })
    )
  )
})

it('a search looks through the whole text and keeps following live updates', async () => {
  await screen.findByText('First card')
  type('needle')
  await waitFor(() => expect(boardReads(true)).toBe(1))
  await screen.findByText('First card')
  cards.push({ body: 'has the needle too', id: 't_2', status: 'todo', title: 'Second card' })
  act(() => frame({ cursor: 2, events: [{ id: 2, kind: 'created', task_id: 't_2' }] }))
  await screen.findByText('Second card')
  expect(boardReads(true)).toBe(2)
  const before = boardReads(false)
  type('') // the same event marked the other form old, so it is read again at once
  await waitFor(() => expect(boardReads(false)).toBe(before + 1))
  await screen.findByText('Second card')
})

it('a move during a search changes both cached forms, and a refused one restores both', async () => {
  await screen.findByText('First card')
  type('needle')
  await waitFor(() => expect(laneOf(['full'])).toBe('todo'))
  let refuse = (_error: Error) => {}
  patchAnswer = () => new Promise((_resolve, reject) => (refuse = reject))
  await moveToReady()
  await waitFor(() => expect([laneOf([]), laneOf(['full'])]).toEqual(['ready', 'ready']))
  type('') // the search ends while the move is still on its way
  const never = new Promise<never>(() => {})
  rest.mockImplementation(() => never) // no new board from here on: only the restore can put it right
  await act(async () => refuse(new Error('409: no')))
  await waitFor(() => expect([laneOf([]), laneOf(['full'])]).toEqual(['todo', 'todo']))
})
