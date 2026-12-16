const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const React = require('react')
const ts = require('typescript')
const { runInSandbox } = require('./vm-sandbox.cjs')
const h = React.createElement

const row = (id, strategy_id, review_decision = 'pending', status = 'on_demand', produced_by_attempt = 'recent') =>
  ({ id, draft_id: id, strategy_id, review_decision, status, produced_by_attempt, review_revision: 1 })
const source = (id, start = 10) => ({ id, title: '片段 ' + id, scenes: [{ id: id + '-scene', start, end: start + 11, evidence: '原片依据 ' + id }] })
const response = (body, rows) => ({
  action: body.action,
  variants: body.variants.map(({ variant_id, review_revision }) => ({
    ...rows.find(r => r.id === variant_id),
    review_revision: review_revision + 1,
    review_decision: { adopt: 'adopted', reject: 'rejected', withdraw: 'withdrawn', retry: 'adopted' }[body.action],
    status: body.action === 'adopt' || body.action === 'retry' ? 'queued' : 'cancelled',
  })),
})

async function page(initial, run, behavior) {
  const { Window } = await import('happy-dom')
  const env = new Window({ url: 'http://localhost/' })
  const values = { window: env, document: env.document, navigator: env.navigator, IS_REACT_ACT_ENVIRONMENT: true }
  const saved = Object.fromEntries(Object.keys(values).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]))
  for (const [key, value] of Object.entries(values)) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value })
  const { createRoot } = require('react-dom/client')
  const calls = [], changes = [], previews = []
  let counter = 0
  let current = initial
  const file = path.join(__dirname, '../src/features/studio/CandidateReviewPanel.tsx')
  const compiled = ts.transpileModule(fs.readFileSync(file, 'utf8'), { compilerOptions: {
    target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText
  const exports = {}
  const mocks = {
    react: React, 'react/jsx-runtime': require('react/jsx-runtime'), 'react-i18next': { useTranslation() {} },
    '../../i18n': { t: (text, vars = {}) => text.replace(/\{\{(\w+)\}\}/g, (_, key) => vars[key] ?? key) },
    '../../analytics/workflow': { telemetryId: () => `case-${++counter}` },
    '../../ui': {
      Btn: ({ children, disabled, onClick }) => h('button', { disabled, onClick }, children),
      Section: ({ id, title, children }) => h('section', { id }, h('h2', null, title), children),
      Dialog: ({ open, title, description, children, footer }) => open && h('div', { role: 'dialog' }, title, description, children, footer),
      fmtDuration: String,
    },
    './platformLabel': { platformLabel: id => id },
    './api': {
      errorText: error => error?.message ?? '示例异常',
      studioApi: { reviewCandidates: async (project, command) => {
        const req = JSON.parse(JSON.stringify(command))
        calls.push({ project, ...req })
        return behavior ? behavior(req, current, calls) : response(req, current)
      } },
    },
  }
  runInSandbox(compiled, { exports, require: name => {
    assert.ok(name in mocks, name)
    return mocks[name]
  } })
  const host = env.document.createElement('div')
  env.document.body.appendChild(host)
  const root = createRoot(host)
  const click = async (node) => { assert.ok(node); await React.act(async () => node.click()) }
  const { default: Panel } = exports
  function App() {
    const [variants, setVariants] = React.useState(initial)
    current = variants
    return h(Panel, { projectId: 'test-project', reviewAttemptId: 'recent', variants, drafts: initial.map(r => source(r.id)), onPreview: scene => previews.push(scene),
      onChanged: updated => {
        changes.push(updated)
        if (updated) setVariants(prev => prev.map(old => updated.find(r => r.id === old.id) || old))
      },
    })
  }
  const byText = (text, node = host) => [...node.querySelectorAll('button')].find(b => b.textContent === text)
  const article = key => [...host.querySelectorAll('article')].find(a => a.querySelector('h3')?.textContent === '片段 ' + key)
  try {
    await React.act(async () => root.render(h(App)))
    await run({ host, calls, changes, previews, click, byText, article })
  } finally {
    await React.act(async () => root.unmount())
    env.close()
    for (const [key, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  }
}

test('review starts unselected, previews original time, and adopts only the selected platform versions as one batch', async () => {
  await page([row('a', 'douyin'), row('b', 'bilibili'), row('other', 'douyin'), row('old', 'bilibili', 'pending', 'on_demand', 'older')],
    async ({ calls, previews, host, click, byText, article }) => {
      assert.equal(byText('采纳所选（0）').disabled, true)
      assert.ok([...host.querySelectorAll('input[type=checkbox]')].every(box => !box.checked))
      assert.equal(article('old'), undefined)
      assert.equal(calls.length, 0)
      await click(byText('查看原片', article('a')))
      assert.equal(previews[0].start, 10)
      assert.match(previews[0].evidence, /原片依据 a/)
      assert.equal(calls.length, 0)
      await click(article('a').querySelector('input')); await click(article('b').querySelector('input'))
      assert.match(host.textContent, /douyin待审 2 · 已选 1 · 失败 0/)
      assert.match(host.textContent, /bilibili待审 1 · 已选 1 · 失败 0/)
      await click(byText('采纳所选（2）'))
      assert.deepEqual(calls, [{ project: 'test-project', review_attempt_id: 'recent', action: 'adopt', idempotency_key: 'r-case-1',
        variants: [{ variant_id: 'a', review_revision: 1 }, { variant_id: 'b', review_revision: 1 }] }])
      assert.ok(byText('确认并生成这条', article('other')))
    })
})

test('reject, readopt, cancel withdrawal, withdraw and readopt use the current decision revision', async () => {
  await page([row('a', 'douyin')], async ({ calls, host, click, byText, article }) => {
    await click(byText('拒绝候选', article('a')))
    assert.match(article('a').textContent, /已拒绝/)
    await click(byText('重新采纳并生成', article('a')))
    await click(byText('撤回采纳', article('a')))
    let dialog = host.querySelector('[role="dialog"]')
    assert.match(dialog.textContent, /已下载的文件不会被删除/)
    await click(byText('取消', dialog))
    assert.equal(calls.length, 2)
    await click(byText('撤回采纳', article('a')))
    dialog = host.querySelector('[role="dialog"]')
    await click(byText('确认撤回', dialog))
    assert.match(article('a').textContent, /已撤回/)
    await click(byText('重新采纳并生成', article('a')))
    assert.deepEqual(calls.map(req => [req.action, req.variants[0].review_revision]), [
      ['reject', 1], ['adopt', 2], ['withdraw', 3], ['adopt', 4],
    ])
  })
})

test('retry selected failures ignores selected pending and completed items', async () => {
  await page([row('fail', 'douyin', 'adopted', 'failed'), row('done', 'bilibili', 'adopted', 'completed'), row('pending', 'bilibili')],
    async ({ calls, click, byText, article }) => {
      assert.equal(byText('仅重试所选失败项（0）').disabled, true)
      await click(article('fail').querySelector('input')); await click(article('pending').querySelector('input'))
      await click(article('done').querySelector('input'))
      await click(byText('仅重试所选失败项（1）'))
      assert.deepEqual(calls.map(req => [req.action, req.variants]), [['retry', [{ variant_id: 'fail', review_revision: 1 }]]])
      assert.ok(byText('采纳所选（1）'))
    })
})

test('batch reject and confirmed withdrawal send only the selected rows of the correct state', async () => {
  await page([row('reject1', 'douyin'), row('reject2', 'bilibili'), row('skip', 'bilibili'),
    row('withdraw1', 'douyin', 'adopted', 'completed'), row('withdraw2', 'bilibili', 'adopted', 'completed'),
    row('history', 'douyin', 'adopted', 'completed', 'old')], async ({ calls, host, click, byText, article }) => {
    assert.equal(byText('拒绝所选（0）').disabled, true)
    assert.equal(byText('撤回所选（0）').disabled, true)
    for (const id of ['reject1', 'reject2', 'withdraw1', 'withdraw2']) await click(article(id).querySelector('input'))
    await click(byText('拒绝所选（2）'))
    assert.deepEqual(calls.map(req => [req.action, req.variants.map(v => v.variant_id)]), [['reject', ['reject1', 'reject2']]])
    await click(byText('撤回所选（2）'))
    let dialog = host.querySelector('[role="dialog"]')
    assert.match(dialog.textContent, /片段 withdraw1/)
    assert.match(dialog.textContent, /片段 withdraw2/)
    await click(byText('取消', dialog))
    assert.equal(calls.length, 1)
    await click(byText('撤回所选（2）'))
    dialog = host.querySelector('[role="dialog"]')
    await click(byText('确认撤回', dialog))
    assert.deepEqual(calls.map(req => [req.action, req.variants.map(v => v.variant_id)]), [
      ['reject', ['reject1', 'reject2']], ['withdraw', ['withdraw1', 'withdraw2']],
    ])
    assert.match(article('skip').textContent, /待审核/)
    assert.equal(article('history'), undefined)
  })
})

test('three candidate moments for two platforms submit exactly six variants in one command', async () => {
  const choices = ['one', 'two', 'three'].flatMap(clip => ['douyin', 'bilibili'].map(platform => row(clip + '-' + platform, platform)))
  await page([...choices, row('skip', 'douyin'), row('old', 'bilibili', 'pending', 'on_demand', 'old')], async ({ calls, click, byText, article }) => {
    for (const variant of choices) await click(article(variant.id).querySelector('input'))
    await click(byText('采纳所选（6）'))
    assert.equal(calls.length, 1)
    assert.equal(calls[0].action, 'adopt')
    assert.deepEqual(calls[0].variants.map(v => v.variant_id).sort(), choices.map(v => v.id).sort())
    assert.ok(byText('确认并生成这条', article('skip')))
  })
})

test('an uncertain request resends with the same key, but a conflict refreshes and clears selection', async () => {
  await page([row('one', 'douyin'), row('two', 'douyin')], async ({ calls, changes, host, click, byText, article }) => {
    await click(article('one').querySelector('input'))
    await click(byText('采纳所选（1）'))
    assert.match(host.querySelector('[role="alert"]').textContent, /断线/)
    await click(byText('采纳所选（1）'))
    assert.equal(calls[0].idempotency_key, calls[1].idempotency_key)
    await click(article('two').querySelector('input'))
    await click(byText('采纳所选（1）'))
    assert.notEqual(calls[1].idempotency_key, calls[2].idempotency_key)
    assert.equal(byText('采纳所选（0）').disabled, true)
    assert.match(host.querySelector('[role="alert"]').textContent, /候选状态已变化/)
    assert.equal(changes.length, 2)
    assert.equal(changes[1], undefined)
  }, (req, rows, calls) => {
    if (calls.length === 1) throw new Error('断线')
    if (calls.length === 3) throw { response: { status: 409 } }
    return response(req, rows)
  })
})
