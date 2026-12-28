import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { browserFiles, compare, notices, sourceFiles } from './t18_web.mjs'

test('frozen source subset matches, missing and altered files fail', t => {
  const dir = mkdtempSync(join(tmpdir(), 'kf-t18-'))
  t.after(() => rmSync(dir, { recursive: true }))
  const files = sourceFiles()
  assert.equal(files.size, 17)
  assert.equal(compare(dir, files).length, 17)
  for (const [name, data] of files) {
    mkdirSync(dirname(join(dir, name)), { recursive: true })
    writeFileSync(join(dir, name), data)
  }
  assert.deepEqual(compare(dir, files), [])
  const altered = Buffer.from(files.get('web/index.html'))
  altered[0] ^= 1
  writeFileSync(join(dir, 'web/index.html'), altered)
  assert.deepEqual(compare(dir, files), ['changed web/index.html'])
})

test('undeclared resources and masked extensions are rejected', t => {
  const dir = mkdtempSync(join(tmpdir(), 'kf-t18-'))
  t.after(() => rmSync(dir, { recursive: true }))
  const names = ['.env', 'logo.svg', 'weights.onnx', 'fake.ts', 'archive.zip']
  for (const name of names) writeFileSync(join(dir, name), 'fixture')
  assert.deepEqual(compare(dir, new Map()).sort(), names.map(n => 'excluded ' + n).sort())
})

test('React, router, Lucide, Feather and Vite attribution are retained', () => {
  const text = notices()
  for (const phrase of ['Meta Platforms', 'React Training', 'Lucide Contributors', 'Cole Bemis', 'VoidZero']) {
    assert.ok(text.includes(phrase), phrase)
  }
  assert.equal(text.match(/ SHA-256 [a-f0-9]{64}\n/g).length, 6)
})

test('KnowFlow bundle requires all eight authorized SVGs and exact notices, with no extras', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'kf-t18-'))
  t.after(() => rmSync(dir, { recursive: true }))
  const files = await browserFiles()
  const svg = [...files.keys()].filter(name => name.endsWith('.svg'))
  assert.equal(files.size, 12)
  assert.equal(svg.length, 8)
  for (const [name, bytes] of files) {
    mkdirSync(dirname(join(dir, name)), { recursive: true })
    writeFileSync(join(dir, name), bytes)
  }
  assert.deepEqual(compare(dir, files), [])
  for (const name of [...svg, 'THIRD-PARTY-NOTICES.txt']) {
    const path = join(dir, name)
    rmSync(path)
    assert.deepEqual(compare(dir, files), ['missing ' + name])
    const changed = Buffer.from(files.get(name))
    changed[0] ^= 1
    writeFileSync(path, changed)
    assert.deepEqual(compare(dir, files), ['changed ' + name])
    writeFileSync(path, files.get(name))
  }
  writeFileSync(join(dir, 'other.svg'), files.get('logo.svg'))
  assert.deepEqual(compare(dir, files), ['excluded other.svg'])
})
