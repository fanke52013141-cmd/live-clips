const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const { runInSandbox } = require('./vm-sandbox.cjs')

const source = fs.readFileSync(path.join(__dirname, '../src/components/collectionSelection.ts'), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
})
const moduleUnderTest = { exports: {} }
runInSandbox(outputText, { module: moduleUnderTest, exports: moduleUnderTest.exports })
const { allVisibleClipsSelected, toggleVisibleClips } = moduleUnderTest.exports

test('a selected clip hidden by search does not mean its visible matches are selected', () => {
  assert.equal(allVisibleClipsSelected(new Set(['hidden']), ['visible']), false)
  assert.equal(allVisibleClipsSelected(new Set(['visible', 'hidden']), ['visible']), true)
})

test('select all merges visible matches without losing selections hidden by the filter', () => {
  assert.deepEqual([...toggleVisibleClips(['hidden', 'visible1'], ['visible1', 'visible2'])], ['hidden', 'visible1', 'visible2'])
})

test('deselecting all search results leaves hidden selections intact', () => {
  assert.deepEqual([...toggleVisibleClips(['hidden1', 'visible1', 'hidden2', 'visible2'], ['visible1', 'visible2'])], ['hidden1', 'hidden2'])
})

test('no matches are not selected and never clear the existing selection', () => {
  assert.equal(allVisibleClipsSelected(new Set(['hidden']), []), false)
  assert.deepEqual([...toggleVisibleClips(['hidden'], [])], ['hidden'])
})
