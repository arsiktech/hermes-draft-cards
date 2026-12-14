// Run with: node --experimental-vm-modules --test tests/desktop-attachments.test.mjs
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import vm from 'node:vm'

const source = await readFile(new URL('../desktop/plugin.js', import.meta.url), 'utf8')
const plugin = new vm.SourceTextModule(source)
await plugin.link(() => new vm.SyntheticModule([], () => {}))
await plugin.evaluate()
const { diffFiles, fileName, fileState } = plugin.namespace.__test__

test('a stale alias cannot disguise the file or enable approval', () => {
  const file = { path: '/example/actual.txt', name: 'other.pdf' }
  assert.equal(fileName(file), 'actual.txt')
  assert.equal(fileState({ attachment_states: ['ok'] }, file, 0), 'changed')
  assert.equal(fileState({}, { ...file, name: 'actual.txt' }, 0), 'unchecked')
  assert.equal(fileName({ path: 'C:\\example\\photo.jpg' }), 'photo.jpg')
  assert.doesNotMatch(fileName({ path: '/example/name\nheader' }), /\n/)
})
const first = { path: '/example/a.pdf', sha256: 'one' }
const second = { path: '/example/b.pdf', sha256: 'one' }

test('removing a copy with identical bytes shows exactly the removed file', () => {
  const changes = diffFiles([first, second], [second])
  assert.deepEqual(Array.from(changes, ({ f, t }) => [f.path, t]), [[second.path, 'eq'], [first.path, 'del']])
})

test('changing a filename or replacing the contents both require visible changes', () => {
  for (const replacement of [second, { ...first, sha256: 'two' }]) {
    assert.deepEqual(Array.from(diffFiles([first], [replacement]), item => item.t), ['add', 'del'])
  }
})
