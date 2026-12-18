const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs'), path = require('node:path'), Module = require('node:module'), ts = require('typescript')

function read(name) {
  const file = path.resolve(__dirname, `../src/features/studio/${name}.ts`), m = new Module(file, module)
  m._compile(ts.transpileModule(fs.readFileSync(file, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText, file)
  return m.exports
}
const { replaceSubtitleTerm, updateSubtitleText, validSubtitleText, subtitleExportState } = read('subtitleEdits')
const cues = [{ id: 1, start: 3, end: 4, text: 'C++ and C++' }, { id: 2, start: 5, end: 8, text: ' CXX ' }]

test('batch correction matches a literal term throughout the draft without changing cue times', () => {
  const patch = updateSubtitleText({}, cues[1], 'CXX and C++')
  assert.deepEqual(replaceSubtitleTerm(cues, patch, 'C++', '$1'), {
    count: 2, changes: { 1: '$1 and $1', 2: 'CXX and $1' },
  })
  assert.deepEqual(cues.map(cue => [cue.start, cue.end]), [[3, 4], [5, 8]])
  assert.deepEqual(patch, { 2: 'CXX and C++' })
})

test('undo to the confirmed cue produces no write; empty or overlong changes cannot be applied', () => {
  const starting = updateSubtitleText({}, cues[0], 'draft change')
  assert.deepEqual(updateSubtitleText(starting, cues[0], cues[0].text), {})
  assert.equal(replaceSubtitleTerm(cues, starting, ' ', 'X').count, 0)
  assert.equal(validSubtitleText('   '), false)
  assert.equal(validSubtitleText('🎞'.repeat(600)), true)
  assert.equal(validSubtitleText('🎞'.repeat(601)), false)
})

test('all supported languages have their own edit labels and affected-output warning', () => {
  const { subtitleRevisionCopy } = read('subtitleRevisionCopy')
  const copies = ['zh', 'en', 'ja', 'ko', 'es', 'pt-BR', 'ru', 'fr'].map(subtitleRevisionCopy)
  assert.equal(new Set(copies.map(copy => copy.title)).size, 8)
  for (const copy of copies) assert.deepEqual(Object.keys(copy), Object.keys(copies[0]))
})

test('restored text does not hide regeneration for a platform still linked to a stale render', () => {
  const original = { job_id: 'A', status: 'completed' }
  const revised = { job_id: 'B', status: 'completed' }
  const history = [revised, original]
  assert.deepEqual(subtitleExportState(history, ['B']).eligible, [original])
  const platform = subtitleExportState(history, [], 'B')
  assert.equal(platform.stalePlatform, false)
  const restoring = subtitleExportState(history, ['B'], 'B')
  assert.equal(restoring.stalePlatform, true)
  assert.deepEqual(restoring.eligible, [])
})
