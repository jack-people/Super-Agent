'use strict';
// Headless DOM/API contract smoke test; not a real-browser visual test.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

class Element {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.events = {};
    this._value = '';
    this.textContent = '';
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.style = {};
    this.className = '';
    this.scrollTop = 0;
    this.scrollHeight = 24;
    this.clientHeight = 0;
  }
  get value() { return this.tag === 'select' && !this._value ? (this.children[0]?.value || '') : this._value; }
  set value(value) { this._value = value; }
  get options() { return this.children; }
  append(...children) { for (const child of children) { if (child.tag === 'fragment') this.children.push(...child.children); else this.children.push(child); } }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  addEventListener(name, fn) { this.events[name] = fn; }
  querySelector(selector) { for (const child of this.children) { if (child.className.split(' ').includes(selector.slice(1))) return child; const found = child.querySelector(selector); if (found) return found; } return null; }
  focus() {}
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.className.split(' ').includes(selector.slice(1)) ? [child] : []),
      ...child.querySelectorAll(selector)
    ]);
  }
  scrollIntoView() { Element.lastScroll = this.textContent; }
  setAttribute(name, value) { this[name] = value; }
  async fire(name) { if (this.events[name]) await this.events[name]({ preventDefault() {}, key: '' }); }
  click() { return this.fire('click'); }
  showModal() { this.open = true; }
  close() { this.open = false; return this.fire('close'); }
}

function mountDashboard(initialAuthed, clarifyFirst = false, scenario = null) {
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  const elements = new Map(ids.map(id => [id, new Element(['actor', 'executor-mode'].includes(id) ? 'select' : 'div')]));
  const document = { getElementById: id => elements.get(id), createElement: tag => new Element(tag), createDocumentFragment: () => new Element('fragment') };
  const status = { repository: 'example/demo', allowed_actors: ['local-user'], mode: 'simulation', executor_modes: ['opensandbox', 'simulation'], database_backend: 'postgresql', workers: 2, auto_accept: false, max_attempts: 5, authenticated: initialAuthed };
  const posts = [];
  let tasks = scenario?.initialTasks || [], threads = [], loseFirstResponse = true, randomId = 0;
  const question = '请补充需要测试的功能和预期结果。';
  const clarification = { seq: 1, kind: 'issue', actor: 'local-user', decision: 'clarify', text: '测试', clarification_prompt: question };
  const result = (data, code = 200) => ({ ok: code < 400, status: code, text: async () => JSON.stringify(data) });
  async function fetch(url, options) {
    if (scenario && url === '/api/events' && options.method === 'GET') {
      scenario.lookups++;
      const original = posts.at(-1).payload;
      const saved = {...original, decision:'answered'};
      return result({events: [{...saved, external_id:'other', decision:'ignored'},
        {...saved, source:'feishu', decision:'ignored'}, ...(scenario.missing ? [] : [saved])]});
    }
    if (options.method === 'POST') {
      const payload = JSON.parse(options.body);
      posts.push({ url, payload, headers: options.headers });
      if (url === '/api/auth/session') {
        if (payload.token !== 'local-test-token-123456') return result({ error: 'invalid token' }, 401);
        status.authenticated = true;
        return result({ authenticated: true });
      }
      if (url === '/api/auth/logout') {
        status.authenticated = false;
        return result({ authenticated: false });
      }
      if (!status.authenticated && options.headers['X-Super-Agent-Token'] !== 'local-test-token-123456') {
        return result({ error: 'valid session or X-Super-Agent-Token required' }, 401);
      }
      if (url === '/api/sidebar/delete') {
        if (payload.kind === 'thread') threads = threads.filter(t => t.id !== payload.id);
        else if (payload.kind === 'conversation') tasks = tasks.filter(t => t.thread_id !== payload.id);
        else tasks = tasks.filter(t => (payload.kind === 'work' ? t.work_id : t.id) !== payload.id);
        return result({ok:true});
      }
      if (url === '/api/tasks/reviewed/delivery') {
        assert.equal(payload.digest, 'snapshot-digest');
        if (payload.action === 'list') return result({files:[{name:'web.py',size:12,kind:'本轮加入'}],baseline:'上一轮快照'});
        if (payload.action === 'file') return result({text:'<script>untrusted file</script>'});
        if (payload.action === 'folder') return result({opened:false,path:'out/example'});
        if (payload.action === 'accept') { tasks[0].status = 'accepted'; return result({status:'accepted'}); }
      }
      if (url === '/api/settings/executor-mode') {
        status.mode = payload.mode;
        return result({ mode: status.mode });
      }
      if (['/api/tasks/task-1/pause','/api/tasks/task-1/resume'].includes(url)) {
        tasks[0].status = url.endsWith('/pause') ? 'paused' : 'queued';
        return result({status:tasks[0].status});
      }
      if (url === '/api/events') {
        if (scenario?.rounds) {
          const id = 'task-' + (tasks.length + 1);
          const thread_id = payload.kind === 'issue' ? 'thread-' + id : tasks[0].thread_id;
          tasks.unshift({id, thread_id, thread_title:'Original', title:payload.text, work_id:id, status:'blocked'});
          return result({decision:'accepted', task_id:id, thread_id});
        }
        if (scenario) {
          threads = [{id:'th-clarify', external_key:payload.thread_key, status:'answered', has_tasks:false}];
          if (scenario.task) {
            tasks = [{id:'task-1', title:'existing', status:'ready_for_review'}];
            threads[0].has_tasks = true;
            threads[0].status = 'active';
          }
          if (scenario.disconnected) throw Object.assign(new Error('aborted'), {name:'AbortError'});
          await new Promise(resolve => { scenario.finish = resolve; });
          assert.equal(options.signal.aborted, false);
          return result({decision:'answered', thread_id:'th-clarify'});
        }
        if (clarifyFirst && payload.kind === 'issue') {
          if (loseFirstResponse) {
            loseFirstResponse = false;
            threads = [{ id: 'th-clarify', external_key: payload.thread_key, title: payload.text, status: 'awaiting_clarification', has_tasks: false }];
            throw new Error('lost clarification response');
          }
          return result({ decision: 'clarify', duplicate: true, thread_id: 'th-clarify', task_id: null, clarification_prompt: question });
        }
        if (clarifyFirst) {
          threads[0].status = 'active';
          threads[0].has_tasks = true;
          tasks = [{ id: 'task-1', title: payload.text, status: 'queued' }];
          return result({ decision: 'accepted', task_id: 'task-1' });
        }
        if (loseFirstResponse) {
          loseFirstResponse = false;
          tasks = [{ id: 'task-1', title: '<img src=x onerror=alert(1)>', actor: 'local-user', status: 'failed', attempt: 4, result: null }];
          throw new Error('lost response after server accepted');
        }
        return result({ decision: 'accepted', duplicate: true, task_id: 'task-1' });
      }
      return result({ ok: true });
    }
    if (url === '/api/route-traces') return result({ traces:[{
      recorded_at:new Date().toISOString(), event_key:'abcdef123456', intent:'progress', decision:'answered',
      candidates:['gate','interaction'], proposed:'progress', decision_ms:3
    }] });
    if (url === '/api/status') return result(status);
    if (url === '/api/sidebar') return result({ tasks, threads });
    if (scenario?.rounds && url.startsWith('/api/tasks/')) {
      const task = tasks.find(t => url.endsWith('/' + t.id));
      return result({task, logs:[], thread:{id:task.thread_id, title:task.thread_title,
        external_key:'web:' + task.thread_id}});
    }
    if (url === '/api/tasks') return result({ tasks });
    if (url === '/api/threads') return result({ threads });
    if (url === '/api/threads/th-clarify') return result({ thread: threads[0], events: scenario ? [
      {source:'manual', external_id:'other', final_answer:'earlier'},
      {...posts.at(-1).payload, id:'answer-current', decision:'answered', final_answer:'result\n1 2 3'}
    ] : [clarification], tickets: tasks });
    if (url === '/api/tasks/task-1') return result({
      task: tasks[0],
      progress: {goal:'跨轮目标', status:tasks[0].status, history:[tasks[0],{id:'prior',status:'blocked'}],
                 evidence:['已保存进度。'], next_action:'请核对结果。'},
      thread: threads[0] || { id: 'th-1', external_key: 'web:task-1' },
      thread_events: scenario?.task ? [
        {event_id:'answer-current', source:'manual', final_answer:'result\n1 2 3'},
        {event_id:'newer', source:'manual', final_answer:'different answer'}
      ] : clarifyFirst ? [clarification] : [
        { seq: 1, kind: 'issue', actor: 'local-user', decision: 'accepted', received_at: null, text: '<script>bad()</script>' }
      ],
      logs: [{ at: null, level: 'info', message: '<script>bad()</script>' }]
    });
    throw new Error('Unexpected API path: ' + url);
  }
  const sandbox = { document, fetch, AbortController, crypto: { randomUUID: () => 'random-' + (++randomId) }, setTimeout, clearTimeout, setInterval: () => 0, console };
  if (scenario) {
    if (scenario.history) sandbox.history = scenario.history;
    scenario.lookups = 0;
    scenario.timers = new Map();
    sandbox.setTimeout = (fn, ms) => {
      if (ms === 3000) { fn(); return; }
      scenario.timers.set(fn, ms);
      return fn;
    };
    sandbox.clearTimeout = fn => scenario.timers.delete(fn);
  }
  vm.runInNewContext(script, sandbox, { filename: 'web/index.html' });
  return { elements, posts, confirm: answer => { sandbox.confirm = () => answer; } };
}

const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  for (const scenario of [{}, {disconnected:true}, {disconnected:true, task:true}, {disconnected:true, missing:true}]) {
    const page = mountDashboard(true, false, scenario);
    await flush(); await flush();
    const field = page.elements.get('task-text');
    field.value = '运行测试样例';
    await field.fire('input');
    Element.lastScroll = '';
    const pending = page.elements.get('new-task-form').fire('submit');
    if (!scenario.disconnected) {
      assert.ok([...scenario.timers.values()].includes(180000));
      for (const [fn, ms] of scenario.timers) if (ms <= 15000) fn();
      assert.match(page.elements.get('submit-feedback').textContent, /请勿重复发送/);
      assert.equal(page.elements.get('submit-task').disabled, true);
      scenario.finish();
    }
    await pending;
    assert.equal(page.posts.length, 1);
    assert.equal(scenario.lookups, scenario.missing ? 5 : Number(Boolean(scenario.disconnected)));
    if (scenario.missing) {
      assert.match(page.elements.get('submit-error').textContent, /暂未确认/);
      assert.equal(field.value, '运行测试样例');
    } else {
      assert.equal(page.elements.get('submit-error').hidden, true);
      assert.equal(field.value, '');
      assert.equal(Element.lastScroll, 'result\n1 2 3');
      if (scenario.task) {
        field.value = '再运行一次';
        await field.fire('input');
        Element.lastScroll = '';
        await page.elements.get('new-task-form').fire('submit');
        assert.equal(page.posts.length, 2);
        assert.equal(page.posts[1].payload.kind, 'comment');
        assert.equal(scenario.lookups, 1, 'follow-ups use the original thread instead of the global event list');
        assert.equal(Element.lastScroll, 'result\n1 2 3');
      }
    }
  }
  const review = mountDashboard(true, false, {rounds:true, initialTasks:[{
    id:'reviewed', actor:'local-user', thread_id:'one', title:'Review', status:'ready_for_review',
    result:JSON.stringify({snapshot_id:'snap', snapshot_sha256:'snapshot-digest'})
  }]});
  await flush(); await flush();
  await review.elements.get('task-list').querySelector('.conv-item').click();
  const bar = review.elements.get('detail-body').querySelector('.delivery-actions');
  const btn = label => bar.children.find(b => b.textContent === label);
  await btn('查看文件').click();
  assert.equal(review.elements.get('review').open, true);
  assert.equal(review.elements.get('review-panel').children.at(-1).textContent, '<script>untrusted file</script>');
  await review.elements.get('review-close').click();
  await btn('要求修改').click();
  assert.match(review.elements.get('task-text').value, /继续 reviewed/);
  assert.equal(review.posts.length, 2);
  review.confirm(false);
  await btn('验收通过').click();
  assert.equal(review.posts.length, 2);
  review.confirm(true);
  await btn('验收通过').click();
  assert.equal(review.elements.get('chat-status').textContent, '已验收');
  await btn('打开文件夹').click();
  assert.ok(review.elements.get('action-feedback').textContent.includes('out/example'));
  const settings = mountDashboard(true);
  await flush(); await flush();
  const panel = settings.elements.get('trace-panel');
  panel.open = true;
  await panel.fire('toggle');
  const trace = settings.elements.get('trace-list').children[0];
  assert.equal(trace.children[0].textContent, '进度查询 → 已回答');
  assert.equal(trace.children[2].textContent, '权限检查 → 交互指令');
  assert.equal(trace.children[3].textContent, '初判为进度查询');
  settings.elements.get('executor-mode').value = 'opensandbox';
  await settings.elements.get('executor-mode').fire('change');
  assert.equal(settings.elements.get('apply-executor-mode').disabled, false);
  await settings.elements.get('apply-executor-mode').fire('click');
  assert.equal(settings.posts[0].url, '/api/settings/executor-mode');
  assert.equal(settings.elements.get('mode').textContent, 'OpenSandbox');
  assert.equal(settings.elements.get('database-backend').textContent, 'PostgreSQL');

  // 1. Unauthenticated flow -> fallback sidebar token login -> submit idempotency -> logout
  const manual = mountDashboard(false);
  await flush(); await flush();
  assert.equal(manual.elements.get('repository').textContent, 'example/demo');
  assert.equal(manual.elements.get('submit-task').disabled, true);
  assert.equal(manual.elements.get('executor-mode').disabled, false);
  assert.deepEqual(manual.elements.get('executor-mode').options.map(option => option.textContent), ['OpenSandbox', '模拟执行']);
  assert.equal(manual.elements.get('executor-mode-auth').hidden, false);
  manual.elements.get('executor-mode').value = 'opensandbox';
  await manual.elements.get('executor-mode').fire('change');
  assert.equal(manual.elements.get('apply-executor-mode').disabled, true);
  assert.equal(manual.elements.get('auth-manual-view').hidden, false);
  assert.equal(manual.elements.get('auth-cookie-view').hidden, true);
  manual.elements.get('token').value = 'local-test-token-123456';
  await manual.elements.get('save-token').fire('click');
  assert.equal(manual.elements.get('token').value, '');
  assert.equal(manual.posts[0].url, '/api/auth/session');
  assert.equal(manual.elements.get('auth-cookie-view').hidden, false);
  assert.equal(manual.elements.get('auth-manual-view').hidden, true);
  manual.elements.get('task-text').value = 'test reproduction';
  await manual.elements.get('task-text').fire('input');
  assert.equal(manual.elements.get('submit-task').disabled, false);
  await manual.elements.get('new-task-form').fire('submit');
  assert.match(manual.elements.get('submit-error').textContent, /lost response/);
  assert.equal(manual.elements.get('task-text').value, 'test reproduction');
  await manual.elements.get('new-task-form').fire('submit');
  assert.equal(manual.posts.length, 3);
  assert.equal(manual.posts[1].payload.external_id, manual.posts[2].payload.external_id, 'resubmit after ambiguous failure must retain idempotency key');
  assert.equal(manual.posts[1].headers['X-Super-Agent-Token'], undefined, 'cookie-authenticated submits must not expose token header');
  assert.equal(manual.elements.get('task-text').value, '');
  assert.equal(manual.elements.get('retry-task').disabled, false, 'configured max_attempts=5 permits attempt 4 retry');
  assert.equal(manual.elements.get('cancel-task').disabled, true);
  assert.ok(manual.elements.get('detail-body').children.some(child => child.textContent === '<img src=x onerror=alert(1)>'), 'untrusted titles must remain plain text');
  assert.ok(!/innerHTML|localStorage|sessionStorage/.test(script));
  manual.elements.get('trace-panel').open = true;
  await manual.elements.get('trace-panel').fire('toggle');
  await manual.elements.get('clear-token').fire('click');
  assert.equal(manual.elements.get('trace-list').children[0].textContent, '请先认证后查看');
  assert.equal(manual.posts[3].url, '/api/auth/logout');
  assert.equal(manual.elements.get('retry-task').disabled, true);

  // 2. Auto-authenticated launch URL cookie flow (zero token interaction)
  const auto = mountDashboard(true);
  await flush(); await flush();
  assert.equal(auto.elements.get('auth-cookie-view').hidden, false);
  assert.equal(auto.elements.get('auth-manual-view').hidden, true);
  auto.elements.get('task-text').value = 'cookie auth chat prompt';
  await auto.elements.get('task-text').fire('input');
  assert.equal(auto.elements.get('submit-task').disabled, false);
  await auto.elements.get('new-task-form').fire('submit');
  await auto.elements.get('new-task-form').fire('submit');
  assert.equal(auto.posts.length, 2);
  assert.equal(auto.posts[0].url, '/api/events');
  assert.equal(auto.posts[0].payload.kind, 'issue');
  assert.ok(auto.posts[0].payload.thread_key.startsWith('web:'));

  // 3. Selecting an active conversation routes follow-up to the same thread_key with kind='comment'
  auto.elements.get('task-text').value = 'follow-up in active thread';
  await auto.elements.get('task-text').fire('input');
  await auto.elements.get('new-task-form').fire('submit');
  assert.equal(auto.posts.length, 3);
  assert.equal(auto.posts[2].payload.kind, 'comment');
  assert.equal(auto.posts[2].payload.thread_key, 'web:task-1');

  const history = {state:null, replaceState(state) { this.state = state; }};
  const rounds = mountDashboard(true, false, {rounds:true, history});
  await flush(); await flush();
  async function sendRound(message) {
    rounds.elements.get('task-text').value = message;
    await rounds.elements.get('task-text').fire('input');
    await rounds.elements.get('new-task-form').fire('submit');
  }
  await sendRound('Original');
  await sendRound('Second goal');
  const picker = rounds.elements.get('round-picker');
  assert.equal(rounds.elements.get('task-list').children.length, 1);
  assert.equal(rounds.elements.get('chat-title').textContent, 'Original');
  assert.equal(picker.options.length, 2);
  assert.equal(picker.value, 'task-2');
  const restored = mountDashboard(true, false, {rounds:true, history,
    initialTasks:[{id:'task-2', thread_id:'thread-task-1', thread_title:'Original', title:'Second goal', status:'blocked'}]});
  await flush(); await flush();
  assert.equal(restored.elements.get('chat-title').textContent, 'Original');
  picker.value = 'task-1';
  await picker.fire('change');
  await sendRound('Third goal');
  assert.equal(rounds.posts[2].payload.thread_key, rounds.posts[1].payload.thread_key);
  assert.equal(rounds.elements.get('task-list').children.length, 1);
  await rounds.elements.get('new-chat-btn').click();
  assert.equal(history.state.conversation, null);
  await sendRound('Other conversation');
  assert.equal(rounds.posts[3].payload.kind, 'issue');
  assert.equal(rounds.elements.get('task-list').children.length, 2);
  rounds.confirm(true);
  await rounds.elements.get('task-list').querySelector('.conv-delete').click();
  assert.equal(rounds.posts.at(-1).payload.kind, 'conversation');
  assert.equal(rounds.elements.get('task-list').children.length, 1);

  const clarify = mountDashboard(true, true);
  await flush(); await flush();
  const field = clarify.elements.get('task-text');
  const form = clarify.elements.get('new-task-form');
  field.value = '测试';
  await field.fire('input');
  await form.fire('submit');
  assert.match(clarify.elements.get('submit-error').textContent, /lost clarification response/);
  await form.fire('submit');
  assert.equal(clarify.posts[0].payload.external_id, clarify.posts[1].payload.external_id);
  assert.equal(clarify.elements.get('submit-error').hidden, true);
  assert.equal(clarify.elements.get('chat-status').textContent, '待补充');
  assert.equal(clarify.elements.get('cancel-task').disabled, true);
  assert.equal(field.value, '');
  const contains = (element, value) => element.textContent === value || element.children.some(child => contains(child, value));
  assert.ok(contains(clarify.elements.get('detail-body'), '请补充需要测试的功能和预期结果。'));
  await clarify.elements.get('new-chat-btn').click();
  await clarify.elements.get('task-list').querySelector('.conv-item').click();
  assert.ok(contains(clarify.elements.get('detail-body'), '请补充需要测试的功能和预期结果。'));
  field.value = '请测试 CSV 导出。';
  await field.fire('input');
  await form.fire('submit');
  assert.equal(clarify.posts[2].payload.kind, 'comment');
  assert.equal(clarify.posts[2].payload.thread_key, clarify.posts[0].payload.thread_key);
  assert.equal(clarify.elements.get('chat-status').textContent, '排队中');
  assert.ok(contains(clarify.elements.get('detail-body'), '请补充需要测试的功能和预期结果。'));
  assert.equal(clarify.elements.get('task-list').children.length, 1);

  assert.ok(contains(clarify.elements.get('detail-body'), '跨轮目标'));
  assert.ok(contains(clarify.elements.get('detail-body'), '第 1 轮 · 已阻断'));
  assert.equal(clarify.elements.get('pause-task').disabled, false);
  await clarify.elements.get('amend-task').click();
  assert.equal(clarify.elements.get('task-text').value, '补充：');
  await clarify.elements.get('pause-task').click();
  assert.equal(clarify.posts.at(-1).url, '/api/tasks/task-1/pause');
  assert.equal(clarify.elements.get('resume-task').disabled, false);
  await clarify.elements.get('resume-task').click();
  assert.equal(clarify.posts.at(-1).url, '/api/tasks/task-1/resume');
  assert.equal(clarify.elements.get('chat-status').textContent, '排队中');

  assert.equal(clarify.elements.get('task-list').querySelector('.conv-delete').disabled, true);
  for (const threadOnly of [true, false]) {
    const view = mountDashboard(true, threadOnly);
    await flush(); await flush();
    view.elements.get('task-text').value = '删除测试';
    await view.elements.get('task-text').fire('input');
    await view.elements.get('new-task-form').fire('submit');
    await view.elements.get('new-task-form').fire('submit');
    const list = view.elements.get('task-list');
    view.confirm(false);
    await list.querySelector('.conv-delete').click();
    assert.equal(view.posts.length, 2);
    view.confirm(true);
    await list.querySelector('.conv-delete').click();
    assert.equal(view.posts.at(-1).url, '/api/sidebar/delete');
    assert.equal(view.posts.at(-1).payload.kind, threadOnly ? 'thread' : 'task');
    assert.equal(list.children.length, 0);
    assert.equal(view.elements.get('chat-title').textContent, '新对话');
  }
  console.log('PASS dashboard: sidebar deletion, authentication, same-thread follow-up, clarification, safe text, retry limit, idempotency');
})().catch(error => { console.error(error); process.exitCode = 1; });
