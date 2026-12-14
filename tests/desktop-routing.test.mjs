// Run with: node --experimental-vm-modules --test tests/desktop-routing.test.mjs
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import vm from 'node:vm'

const source = await readFile(new URL('../desktop/plugin.js', import.meta.url), 'utf8')
const draftId = 'd_0123abcd'
const sessionId = 'company-chat'
const directive = { attrs: { id: draftId, v: '1' }, sessionId, streaming: false }
const version = { v: 1, card: 1, created_at: 0, fields: { body: 'Synthetic draft', to: [], cc: [], bcc: [], subject: 'Test' } }
const record = { id: draftId, session_id: sessionId, kind: 'email', status: 'draft', versions: [version] }

async function fixture({ legacy = false, ambient = legacy } = {}) {
  const current = { owner: { profile: 'company', connectionId: 'local' }, stored: sessionId, runtime: 'runtime-1', connection: 'local' }
  const requests = [], queries = [], notifications = [], submissions = [], cached = [], invalidated = []
  const atom = key => ({ get: () => current[key] })
  const state = legacy ? {} : { focusedSessionOwner: atom('owner'), focusedStoredSessionId: atom('stored'), focusedSessionId: atom('runtime'), connectionId: atom('connection') }
  const sdk = {
    host: { state, notify: notice => notifications.push(notice), composer: { submit: (...args) => { submissions.push(args); return true } } },
    useValue: value => value.get(),
    useQuery: options => { queries.push(options); return options.enabled ? { data: record } : { isPending: true } },
    queryClient: { setQueryData: key => cached.push(key), invalidateQueries: options => invalidated.push(options.queryKey) },
    TRANSCRIPT_DIRECTIVE_AREA: 'transcript.directives',
  }
  const stateSlots = []
  let slot = 0
  const react = {
    createElement: (type, props, ...children) => ({ type, props: { ...props, ...(children.length ? { children } : {}) } }),
    useCallback: fn => fn, useEffect() {}, useMemo: fn => fn(), useRef: value => ({ current: value }),
    useState(value) {
      const i = slot++
      if (!(i in stateSlots)) stateSlots[i] = typeof value === 'function' ? value() : value
      return [stateSlots[i], next => { stateSlots[i] = typeof next === 'function' ? next(stateSlots[i]) : next }]
    },
  }
  const context = vm.createContext({ document: { createElement: () => ({ setAttribute() {} }), head: { appendChild() {} } } })
  const dependency = values => new vm.SyntheticModule(Object.keys(values), function () {
    for (const [name, value] of Object.entries(values)) this.setExport(name, value)
  }, { context })
  const module = new vm.SourceTextModule(source, { context })
  await module.link(name => dependency(name === 'react' ? react : sdk))
  await module.evaluate()
  let render, event
  let duringRequest = () => {}
  module.namespace.default.register({
    register: contribution => { render = contribution.data.render },
    onEvent: (_, listener) => { event = listener },
    onDispose() {},
    rest: async (path, options) => {
      requests.push({ path, options })
      // Default is the active REST profile. Company is available only when scoped.
      if (!ambient && !path.includes('?profile=')) throw new Error('404: no draft in default')
      duringRequest()
      return record
    }
  })
  const mount = node => {
    slot = 0
    return typeof node?.type === 'function' ? node.type(node.props) : node
  }
  const card = (props = directive) => {
    let node = render(props)
    for (let i = 0; i < 4 && !queries.length && typeof node?.type === 'function'; i++) node = mount(node)
    return node
  }
  const hasText = (node, label) => node === label || (node?.props?.children || []).flat(Infinity).some(child => hasText(child, label))
  function action(node, label) {
    if (node?.props?.onClick && hasText(node, label)) return node.props.onClick
    for (const child of (node?.props?.children || []).flat(Infinity)) {
      const found = action(child, label)
      if (found) return found
    }
  }
  return { current, requests, queries, cached, invalidated, submissions, notifications, card, mount, action, event,
    remount: node => { stateSlots.length = 0; return mount(node) },
    duringRequest: callback => { duringRequest = callback } }
}

test('reads the existing draft in the transcript owner, not the active profile', async () => {
  const f = await fixture()
  f.card()
  const result = await f.queries[0].queryFn()
  assert.equal(result.session_id, sessionId)
  assert.equal(f.requests[0].path, `/drafts/${draftId}?profile=company`)
  assert.match(JSON.stringify(f.queries[0].queryKey), /local.*company/)
  f.event({ payload: { id: draftId } })
  assert.equal(JSON.stringify(f.invalidated[0]), JSON.stringify(f.queries[0].queryKey.slice(0, 3)))
})

test('does not read when the chat owner is unresolved, not focused, or on another connection', async () => {
  for (const patch of [{ owner: null }, { stored: 'unrelated', runtime: 'different' }, { connection: 'other' }]) {
    const f = await fixture()
    Object.assign(f.current, patch)
    f.card()
    assert.equal(f.queries.some(query => query.enabled), false)
    assert.equal(f.requests.length, 0)
  }
})

test('does not follow a stale query onto another connection', async () => {
  const f = await fixture()
  f.card()
  f.current.connection = 'other'
  await assert.rejects(f.queries[0].queryFn(), /chat|connection/i)
  assert.equal(f.requests.length, 0)
})

test('preserves the legacy SDK single-profile lookup', async () => {
  const f = await fixture({ legacy: true })
  f.card({ ...directive, sessionId: undefined })
  await f.queries[0].queryFn()
  assert.equal(f.requests[0].path, `/drafts/${draftId}`)
})

test('SDK with owner atoms but no directive session ID keeps the legacy lookup', async () => {
  const f = await fixture({ ambient: true })
  f.card({ attrs: directive.attrs, streaming: false })
  await f.queries[0].queryFn()
  assert.equal(f.requests[0].path, `/drafts/${draftId}`)
  assert.deepEqual(Array.from(f.queries[0].queryKey.slice(-2)), [null, null])
})

test('a present but unresolved session or invalid profile never falls back to ambient', async () => {
  for (const [id, profile] of [[null, 'work'], ['', 'work'], [sessionId, 'Work'], [sessionId, 'x'.repeat(65)]]) {
    const f = await fixture()
    f.current.owner.profile = profile
    f.card({ ...directive, sessionId: id })
    assert.equal(f.queries.some(q => q.enabled), false)
  }
})

function component(node, name) {
  if (node?.type?.name === name) return node.props
  for (const child of (node?.props?.children || []).flat(Infinity)) {
    const found = component(child, name)
    if (found) return found
  }
}

test('edit and discard post to the same owner as the initial read', async () => {
  const f = await fixture()
  const card = f.card()
  const body = f.mount(card)
  const discard = component(body, 'MoreMenu').items.find(item => item.label === 'Discard draft')
  f.action(body, 'Edit')()
  await component(f.mount(card), 'Editor').onSave({ body: 'Edited' })
  await discard.onSelect()
  assert.deepEqual(f.requests.map(r => r.path), [
    `/drafts/${draftId}/edit?profile=company`, `/drafts/${draftId}/state?profile=company`
  ])
  assert.equal(f.requests[0].options.body.fields.body, 'Edited')
  assert.equal(f.requests[1].options.body.status, 'discarded')
  assert.equal(f.submissions.length, 0)
})

test('an inline edit survives remount only for the same owner and version', async () => {
  const f = await fixture()
  const card = f.card()
  f.action(f.mount(card), 'Edit')()
  const editor = component(f.mount(card), 'Editor')
  const edited = { body: 'Not submitted', subject: '', to: '', cc: '', bcc: '' }
  editor.editBuffer.current = { key: editor.editKey, draft: edited }
  const same = component(f.remount(card), 'Editor')
  assert.ok(same)
  const other = { ...card, props: { ...card.props, editKey: 'different profile or version' } }
  assert.equal(component(f.remount(other), 'Editor'), undefined)
  same.onCancel()
  assert.equal(component(f.remount(card), 'Editor'), undefined)
  assert.equal(f.requests.length, 0)
})

test('approval stays with its original profile and does not submit after a gateway switch', async () => {
  const f = await fixture()
  const send = f.action(f.mount(f.card()), 'Send')
  assert.equal(typeof send, 'function')
  f.duringRequest(() => { f.current.owner = { profile: 'company', connectionId: 'other' }; f.current.connection = 'other' })
  await send()
  assert.equal(f.requests[0].path, `/drafts/${draftId}/approve?profile=company`)
  assert.equal(f.requests[0].options.method, 'POST')
  assert.equal(f.submissions.length, 0)
  assert.match(f.notifications[0].message, /not submitted/i)
  assert.equal(JSON.stringify(f.cached[0]), JSON.stringify(f.queries[0].queryKey))
})
