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

async function fixture({ legacy = false } = {}) {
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
  const react = {
    createElement: (type, props, ...children) => ({ type, props: { ...props, ...(children.length ? { children } : {}) } }),
    useCallback: fn => fn, useEffect() {}, useMemo: fn => fn(), useRef: value => ({ current: value }), useState: value => [value, () => {}],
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
      if (!legacy && !path.includes('?profile=')) throw new Error('404: no draft in default')
      duringRequest()
      return record
    }
  })
  const mount = node => typeof node?.type === 'function' ? node.type(node.props) : node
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

test('approval uses the same profile as the display and stops if the owner changes during the request', async () => {
  const f = await fixture()
  const send = f.action(f.mount(f.card()), 'Send')
  assert.equal(typeof send, 'function')
  f.duringRequest(() => { f.current.owner = { profile: 'company', connectionId: 'other' }; f.current.connection = 'other' })
  await send()
  assert.equal(f.requests[0].path, `/drafts/${draftId}/approve?profile=company`)
  assert.equal(f.requests[0].options.method, 'POST')
  assert.equal(f.submissions.length, 0)
  assert.equal(JSON.stringify(f.cached[0]), JSON.stringify(f.queries[0].queryKey))
})
