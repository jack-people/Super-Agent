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
  async fire(name) { if (this.events[name]) await this.events[name]({ currentTarget: this, preventDefault() {}, key: '' }); }
  click() { return this.fire('click'); }
  requestSubmit() { return this.fire('submit'); }
  getBoundingClientRect() { return { right: 280, bottom: 120 }; }
  showPopover() { this.open = true; }
  hidePopover() { this.open = false; }
  showModal() { this.open = true; }
  close() { this.open = false; return this.fire('close'); }
}

function contains(element, value) {
  return element.textContent === value || element.children.some(child => contains(child, value));
}

function mountDashboard(initialAuthed, options = {}) {
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  const elements = new Map(ids.map(id => [id, new Element('div')]));
  const document = new Element('document');
  document.documentElement = new Element('html');
  document.getElementById = id => elements.get(id);
  document.createElement = tag => new Element(tag);
  document.createDocumentFragment = () => new Element('fragment');
  const window = new Element('window');
  window.navigator = {clipboard:options.clipboard};
  window.getSelection = () => options.selection;
  window.innerWidth = options.width || 1280;
  const matchMedia = query => ({
    matches: query.includes('max-width') ? window.innerWidth <= 900 : false,
    addEventListener() {}
  });
  elements.get('submit-task').textContent = html.match(/<button id="submit-task"[^>]*>([^<]*)</)[1];
  const status = {
    dashboard_actor:options.viewer || '',
    repository: 'example/demo', allowed_actors: options.actors || ['local-user'], mode: 'simulation',
    executor_modes: ['opensandbox', 'simulation'], database_backend: 'postgresql', workers: 2,
    auto_accept: false, max_attempts: 5, authenticated: initialAuthed, executor_task_tokens: 0,
    workspace_mode: options.workspaceMode || 'legacy',
    project_selection_enabled: Boolean(options.projects)
  };
  if (options.oldServer) delete status.executor_task_tokens;
  if (options.governed) status.budget_requires_approval = true;
  if (options.models) {
    status.mode = 'direct_model';
    status.model_management = true;
  }
  const models = {
    codex_available:true, per_task:true, labels:{executor:'任务执行', planner:'需求分析与规划'},
    roles:{executor:{provider:'deepseek', deepseek:'', codex:''}, planner:{provider:'deepseek', deepseek:'', codex:''}},
    defaults:{executor:'deepseek-flash', planner:'deepseek-plan'}
  };
  if (options.grouped) {
    const spec = (provider = 'deepseek') => ({provider, deepseek:'', codex:''});
    models.revision = 'a'.repeat(64);
    models.groups = {core:{router:spec(), worker:spec(), verifier:spec(), memory:spec()},
      special:{planner:spec('inherit'), watchdog:spec('inherit')}, overrides:{}};
    models.owners = {executor:'worker', planner:'planner', router:'router', tool_planner:'router',
      context_review:'worker', step_verifier:'verifier', test_generator:'verifier', verifier:'verifier',
      summary:'router', memory:'memory', watchdog:'watchdog'};
    for (const role of Object.keys(models.owners)) models.labels[role] ||= role;
    if (options.modelData) Object.assign(models, options.modelData);
  }
  let projects = (options.projects || []).map(p => ({ ...p }));
  let tasks = (options.initialTasks || []).map(t => ({ ...t }));
  let threads = (options.initialThreads || []).map(t => ({ ...t }));
  const posts = [];
  const processed = (options.initialEvents || []).map(e => ({ ...e }));
  const receipts = options.receipts || new Map();
  const receiptsByExternal = new Map([...receipts.values()].map(r => [r.payload.external_id, r]));
  let receiptSeq = 0;
  let holdReceipts = Boolean(options.holdReceipts);
  let randomId = 0;
  const question = '请补充需要测试的功能和预期结果。';
  const result = (data, code = 200) => ({ ok: code < 400, status: code, headers: { get: () => 'application/json' }, text: async () => JSON.stringify(data) });
  const nowIso = () => new Date().toISOString();

  function ensureThread(threadKey, title, threadStatus = 'active') {
    let thread = threads.find(t => t.external_key === threadKey);
    if (!thread) {
      thread = { id: 'th-' + (threads.length + 1), external_key: threadKey, title: title.split('\n')[0].slice(0, 120), status: threadStatus, has_tasks: false, updated_at: nowIso(), created_at: nowIso(), event_count: 0 };
      threads.unshift(thread);
    }
    return thread;
  }
  function recordEvent(payload, outcome) {
    processed.push({
      seq: processed.length + 1, kind: payload.kind, actor: payload.actor, text: payload.text,
      payload: JSON.stringify(payload),
      source: payload.source, external_id: payload.external_id, repository: payload.repository,
      decision: outcome.decision, task_id: outcome.task_id || null, thread_id: outcome.thread_id || null,
      analysis_failed: outcome.analysis_failed,
      requirement_report: outcome.requirement_report,
      clarification_prompt: outcome.clarification_prompt || '', final_answer: outcome.final_answer || '',
      received_at: nowIso()
    });
    if (outcome.thread_id) {
      const thread = threads.find(t => t.id === outcome.thread_id);
      if (thread) {
        thread.updated_at = nowIso();
        thread.event_count = processed.filter(e => e.thread_id === thread.id).length;
        if (outcome.decision === 'clarify' && !thread.has_tasks) thread.status = 'awaiting_clarification';
      }
    }
    return outcome;
  }
  function resolveEvent(payload) {
    if (options.rejectText && payload.text.includes(options.rejectText)) {
      return { decision: 'rejected', reason: '授权范围不匹配', task_id: null, thread_id: null };
    }
    if (options.rounds) {
      let thread = threads.find(t => t.external_key === payload.thread_key);
      if (!thread) {
        thread = ensureThread(payload.thread_key, payload.text, 'active');
        thread.has_tasks = true;
      }
      const id = 'task-' + (tasks.length + 1);
      tasks.unshift({ id, thread_id: thread.id, thread_title: thread.title, title: payload.text, actor: payload.actor, work_id: id, status: 'blocked', created_at: nowIso(), updated_at: nowIso() });
      return recordEvent(payload, { decision: 'accepted', task_id: id, thread_id: thread.id });
    }
    if (options.analysisFailure && !processed.length) {
      const thread = ensureThread(payload.thread_key, payload.text, 'awaiting_clarification');
      thread.analysis_failed = true;
      return recordEvent(payload, {decision:'clarify', thread_id:thread.id, analysis_failed:true,
        clarification_prompt:'模型服务返回 HTTP 402。请检查账户余额。'});
    }
    if (options.clarifyFirst) {
      let thread = threads.find(t => t.external_key === payload.thread_key);
      if (!thread) {
        thread = ensureThread(payload.thread_key, payload.text, 'awaiting_clarification');
        return recordEvent(payload, { decision: 'clarify', thread_id: thread.id, clarification_prompt: question });
      }
      thread.status = 'active'; thread.has_tasks = true;
      const id = 'task-' + (tasks.length + 1);
      tasks.unshift({ id, thread_id: thread.id, thread_title: thread.title, title: payload.text, actor: payload.actor, work_id: id, status: 'queued', created_at: nowIso(), updated_at: nowIso() });
      return recordEvent(payload, { decision: 'accepted', task_id: id, thread_id: thread.id });
    }
    let thread = threads.find(t => t.external_key === payload.thread_key);
    if (!thread) {
      thread = ensureThread(payload.thread_key, payload.text, 'active');
      thread.has_tasks = true;
      const id = 'task-' + (tasks.length + 1);
      tasks.unshift({ id, thread_id: thread.id, thread_title: thread.title, title: payload.text, actor: payload.actor, work_id: id, status: 'queued', created_at: nowIso(), updated_at: nowIso() });
      return recordEvent(payload, { decision: 'accepted', task_id: id, thread_id: thread.id });
    }
    if (payload.text.includes('进度')) {
      return recordEvent(payload, { decision: 'answered', thread_id: thread.id, final_answer: '当前进度：已完成 2/3。' });
    }
    const existing = tasks.find(t => t.thread_id === thread.id);
    if (!existing) {
      thread.status = 'active'; thread.has_tasks = true;
      const id = 'task-' + (tasks.length + 1);
      tasks.unshift({ id, thread_id: thread.id, thread_title: thread.title, title: payload.text, actor: payload.actor, work_id: id, status: 'queued', created_at: nowIso(), updated_at: nowIso() });
      return recordEvent(payload, { decision: 'accepted', task_id: id, thread_id: thread.id });
    }
    return recordEvent(payload, { decision: 'continued', task_id: existing.id, thread_id: thread.id });
  }
  function receiptView(receipt, duplicate = false) {
    const scope = {
      actor: receipt.payload.actor || 'local-user',
      project_id: receipt.payload.project_id || '',
      thread_key: receipt.payload.thread_key,
    };
    if (receipt.completed) {
      return { status: 'completed', receipt_id: receipt.id, source: 'manual', external_id: receipt.payload.external_id, thread_key: receipt.payload.thread_key, duplicate: Boolean(receipt.result.duplicate || duplicate), ...scope, ...receipt.result };
    }
    return { decision: 'received', status: 'processing', accepted: true, receipt_id: receipt.id, source: 'manual', external_id: receipt.payload.external_id, thread_key: receipt.payload.thread_key, duplicate, ...scope };
  }
  function completeReceipt(receipt) {
    if (!receipt.completed) {
      receipt.result = resolveEvent(receipt.payload);
      receipt.completed = true;
    }
    return receiptView(receipt);
  }
  function createReceipt(payload, headers) {
    const id = 'receipt-' + (++receiptSeq);
    const receipt = { id, payload, completed: false, result: null };
    receipts.set(id, receipt);
    receiptsByExternal.set(payload.external_id, receipt);
    posts.push({ url: '/api/events', payload, headers });
    return receipt;
  }
  function eventView(entry) {
    const { thread_id, external_id, repository, payload, ...rest } = entry;
    return { ...rest, event_id: 'ev-' + entry.seq };
  }
  function threadDetail(thread) {
    return {
      thread,
      events: processed.filter(e => e.thread_id === thread.id).map(e => ({...e, id:'ev-' + e.seq})),
      tickets: tasks.filter(t => t.thread_id === thread.id)
    };
  }
  function taskDetail(task) {
    const thread = threads.find(t => t.id === task.thread_id) || null;
    const detail = {
      task, logs: [],
      thread,
      thread_events: thread ? processed.filter(e => e.thread_id === thread.id).map(eventView) : [],
      assignments: [], artifacts: [], mandate: null
    };
    if (task.id === 'reviewed') {
      detail.progress = { goal: '跨轮目标', status: task.status, history: [task, { id: 'prior', status: 'blocked' }], evidence: ['已保存进度。'], next_action: '请核对结果。' };
      detail.thread_events = [{ event_id: 'answer-current', source: 'manual', final_answer: 'result\n1 2 3' }, { event_id: 'newer', source: 'manual', final_answer: 'different answer' }];
    }
    return detail;
  }

  async function fetch(url, fetchOptions = {}) {
    if (options.requests) options.requests.push(url);
    if (url === '/api/dependencies') return result(options.dependencies);
    if (url === '/api/settings/extensions' && options.extensions) return result(options.extensions);
    if (url === '/api/settings/hooks' && options.extensions) {
      const payload=JSON.parse(fetchOptions.body);
      posts.push({url,payload});
      return result(payload.action==='trial' ? {matched:true,action:'record',reason:'条件匹配'} : options.extensions.hooks);
    }
    if (url === '/api/settings/skills' && options.skills) {
      if (fetchOptions.body) {
        const payload = JSON.parse(fetchOptions.body);
        posts.push({url,payload});
        if (payload.action === 'save') options.skills.skills.push({...payload,id:'new',source:'custom',
          version:'new12345',used_by:[],history:[],files:[]});
        if (payload.action === 'load') return result(options.skills.skills.find(s => s.id === payload.id));
      }
      return result(options.skills);
    }
    if (url === '/api/settings/agent-test' && options.skills) {
      posts.push({url,payload:JSON.parse(fetchOptions.body)});
      return result({status:'completed',model:{provider:'deepseek',model:'demo'},output:'测试成功',
        skills:[options.skills.skills[0]],tools:['read_file'],elapsed_ms:1250,prompt_tokens:15,completion_tokens:5});
    }
    if (url === '/api/settings/agent-flows' && options.flows) {
      if (fetchOptions.body) {
        const payload = JSON.parse(fetchOptions.body);
        posts.push({url,payload});
        if (payload.action === 'check') return result({steps:payload.flow.nodes.map(n =>
          ({name:n.agent || n.confirm,permission:n.agent ? 'read' : 'confirm'})),warnings:[]});
        options.flows = {...payload,revision:'two'};
      }
      return result({...options.flows,supported:true});
    }
    if (url === '/api/settings/advanced') {
      if (fetchOptions.body) {
        const payload = JSON.parse(fetchOptions.body);
        posts.push({url,payload});
        if (payload.revision !== 'one') return result({error:'stale'},409);
      }
      return result({revision:'one',file:'config.local.json',fields:[
        {key:'workers', title:'并发', group:'服务', value:2, default:2, kind:'int', live:false},
        {key:'http_read_per_minute', title:'读取', group:'限流', value:300, default:1200, kind:'int', live:true}
      ]});
    }
    if (fetchOptions.method === 'POST') {
      const payload = JSON.parse(fetchOptions.body);
      if (!status.authenticated) return result({ error: 'valid session or X-Super-Agent-Token required' }, 401);
      if (url === '/api/settings/model-library') {
        const {action, profile} = payload;
        options.onLibrary?.(payload);
        if (action === 'inspect') return result({installed:true,login_state:'no',version:'1.0.0'});
        if (action === 'refresh') return result({models:['first','second'],source:'live'});
        if (action === 'discover') return result({models:['demo-local:1']});
        if (action === 'verify') return result({ok:true});
        const {key, clear_key, ...fields} = profile;
        models.profiles = action === 'remove' ? [] : [{...fields, id:'custom-' + '1'.repeat(32), has_key:Boolean(key)}];
        return result(models);
      }
      if (url === '/api/settings/models') {
        posts.push({ url, payload });
        if (options.saveError) return result({error:'保存失败'}, 400);
        if (payload.groups) {
          assert.equal(payload.revision, models.revision);
          models.revision = 'b'.repeat(64);
          models.groups = payload.groups;
          models.roles.executor = payload.groups.overrides.executor || payload.groups.core.worker;
        } else models.roles = payload.roles;
        return result(models);
      }
      if (url === '/api/settings/tokens') {
        posts.push({ url, payload });
        if (options.saveError) return result({ error: '保存失败' }, 500);
        status.executor_task_tokens = payload.executor_task_tokens;
        return result(payload);
      }
      if (url === '/api/sidebar/delete') {
        posts.push({ url, payload, headers: fetchOptions.headers });
        if (payload.kind === 'thread') threads = threads.filter(t => t.id !== payload.id);
        else if (payload.kind === 'conversation') tasks = tasks.filter(t => t.thread_id !== payload.id);
        else tasks = tasks.filter(t => (payload.kind === 'work' ? t.work_id : t.id) !== payload.id);
        return result({ ok: true });
      }
      if (url === '/api/tasks/reviewed/delivery') {
        posts.push({ url, payload, headers: fetchOptions.headers });
        assert.equal(payload.digest, 'snapshot-digest');
        if (payload.action === 'recheck') {
          const data = JSON.parse(tasks[0].result);
          data.rechecks = [{id:'second', digest:payload.digest, status:'running', heartbeat:new Date().toISOString()}];
          tasks[0].result = JSON.stringify(data);
          return result({status:'rechecking', run_id:'second'});
        }
        if (payload.action === 'list') return result({ files: [{ name: 'web.py', size: 12, kind: '本轮加入' }], baseline: '上一轮快照' });
        if (payload.action === 'file') return result({ text: '<script>untrusted file</script>' });
        if (payload.action === 'folder') return result({ opened: false, path: 'out/example' });
        if (payload.action === 'restore') return result({ opened: false, path: 'out/restored', excluded_files: 2 });
        if (payload.action === 'accept') { tasks[0].status = 'accepted'; return result({ status: 'accepted' }); }
      }
      if (['/api/tasks/task-1/pause', '/api/tasks/task-1/resume'].includes(url)) {
        posts.push({ url, payload, headers: fetchOptions.headers });
        const task = tasks.find(t => t.id === 'task-1');
        task.status = url.endsWith('/pause') ? 'paused' : 'queued';
        return result({ status: task.status });
      }
      if (url === '/api/events') {
        if (options.refuseOnce) {
          options.refuseOnce = false;
          return result({error:'测试请求被拒绝'}, 400);
        }
        const existing = receiptsByExternal.get(payload.external_id);
        if (existing) return result(receiptView(existing, true), 202);
        const receipt = createReceipt(payload, fetchOptions.headers);
        if (options.disconnectOnce && !options.disconnected) {
          options.disconnected = true;
          throw new TypeError('Failed to fetch');
        }
        return result(receiptView(receipt), 202);
      }
      if (url.startsWith('/api/fs/pick')) return result(options.picker || { unavailable: true });
      if (url.startsWith('/api/projects/register')) {
        posts.push({ url, payload, headers: fetchOptions.headers });
        const created = { id: 'proj-local', display_name: payload.display_name || 'repo-local', kind: 'local', status: 'active', repository: payload.repository };
        projects.push(created);
        return result(created, 201);
      }
      if (url === '/api/projects/delete') {
        posts.push({ url, payload });
        const index = projects.findIndex(p => p.id === payload.id);
        if (index === -1 || options.busy) return result({error:'项目仍有任务'},409);
        projects.splice(index, 1);
        return result({id:payload.id, status:'archived'});
      }
      if (url.startsWith('/api/projects?')) {
        posts.push({ url, payload });
        const created = { id: 'proj-new', display_name: payload.display_name, kind: 'managed', status: 'active' };
        projects.push(created);
        return result(created, 201);
      }
      posts.push({ url, payload, headers: fetchOptions.headers });
      return result({ ok: true });
    }
    if (url.startsWith('/api/logs?')) {
      if (options.logData) return result(options.logData);
      const q = new URLSearchParams(url.split('?')[1]);
      const route = {category:'route', at:'2026-01-02', status:'recorded', intent:'progress', decision:'answered',
        trace_id:'a'.repeat(32), candidates:['gate', 'interaction'], proposed:'progress', decision_ms:3};
      const failure = {category:'model', at:'2026-01-01', title:'需求分析与规划', status:'failed', problem:true,
        code:'HTTP 402', reason:'模型账户余额不足或计费受限', advice:'检查账户余额。'};
      return result({fresh:true, identity_bound:true, active:[{title:'模型调用暂停', advice:'等待冷却。'}],
        projects:[{id:'proj-a', name:'项目 A'}], next_cursor:q.has('cursor') ? null : 'older',
        items:[q.has('event_id') || q.has('cursor') || q.has('problems') || q.get('category') === 'model' ? failure : route]});
    }
    if (options.callBodies && url.includes('/body?')) {
      const key = url.split('/')[3];
      assert.ok(Object.hasOwn(options.callBodies, key));
      return result({content_state:'available', body:options.callBodies[key]});
    }
    if (url.startsWith('/api/timeline/row-1/body?')) return result({ content_state:'available', body:'<synthetic example>' });
    if (url.startsWith('/api/timeline?')) {
      if (options.timelineData) return result(options.timelineData);
      const earlier = url.includes('cursor=');
      return result({
        status:'running', decision:null, directive_applied:true, can_read_body:true, can_export:false,
        usage:[{role:'executor', operation:'complete', requests:1, attempts:2, tokens:9, unknown:1}],
        checks:[{checked_at:'2026-01-01', exit_code:0}], next_cursor:earlier ? null : 'older',
        items:[{interaction_id:'row-1', at:'2026-01-01', kind:earlier ? 'message.received' : 'model.started',
          content_state:earlier ? 'expired' : 'available', memories:[]}]
      });
    }
    if (url === '/api/status') return result(status);
    if (url === '/api/settings/models') return result(models);
    if (url.startsWith('/api/fs/dirs')) {
      const qIndex = url.indexOf('?');
      const params = new URLSearchParams(qIndex >= 0 ? url.slice(qIndex + 1) : '');
      const p = params.get('path') || '/home/tester';
      const dirs = p === '/home/tester' ? [{ name: 'repo-local', path: '/home/tester/repo-local' }] : [];
      return result({ path: p, parent: p === '/' ? '' : '/home', roots: ['/'], dirs, truncated: false });
    }
    if (url.startsWith('/api/projects')) return result({ projects: projects.map(p => ({ ...p })) });
    if (url.startsWith('/api/recovery/')) return result({ candidates: [] });
    if (url === '/api/sidebar') return result({ tasks, threads });
    if (url === '/api/tasks') return result({ tasks });
    if (url === '/api/threads') return result({ threads });
    if (url === '/api/events') return result({ events: processed.map(e => ({ ...e })) });
    if (url.startsWith('/api/receipts')) {
      const qIndex = url.indexOf('?');
      const base = qIndex >= 0 ? url.slice(0, qIndex) : url;
      const params = new URLSearchParams(qIndex >= 0 ? url.slice(qIndex + 1) : '');
      let receipt = null;
      if (base === '/api/receipts') {
        receipt = receiptsByExternal.get(params.get('external_id')) || null;
      } else {
        receipt = receipts.get(decodeURIComponent(base.split('/').pop())) || null;
      }
      if (!receipt) return result({ error: 'receipt not found' }, 404);
      if (options.review) return result({...receiptView(receipt), status:'failed', needs_review:true});
      const scopeView = receipt.completed ? completeReceipt(receipt) : receiptView(receipt);
      const wantedProject = params.get('project_id');
      if (wantedProject && (scopeView.project_id || '') !== wantedProject) return result({ error: 'receipt not found' }, 404);
      const wantedActor = params.get('actor');
      if (wantedActor && scopeView.actor && scopeView.actor !== wantedActor) return result({ error: 'receipt not found' }, 404);
      if (holdReceipts && !receipt.completed) return result(receiptView(receipt));
      return result(completeReceipt(receipt));
    }
    if (url.startsWith('/api/tasks/')) {
      const id = decodeURIComponent(url.split('/').pop());
      const task = tasks.find(t => t.id === id);
      if (!task) return result({ error: 'task not found' }, 404);
      return result(taskDetail(task));
    }
    if (url.startsWith('/api/threads/')) {
      const id = decodeURIComponent(url.split('/').pop());
      const thread = threads.find(t => t.id === id);
      if (!thread) return result({ error: 'task not found' }, 404);
      const snapshot = threadDetail(thread);
      if (options.delayThread) {
        const reply = result(JSON.parse(JSON.stringify(snapshot)));
        return new Promise(resolve => { options.delayThread = null; options.resumeThread = () => resolve(reply); });
      }
      return result(snapshot);
    }
    throw new Error('Unexpected API path: ' + url);
  }

  // Deterministic clock so receipt polling can be advanced step by step.
  let now = 0, timerSeq = 0;
  const timers = new Map();
  const fakeSetTimeout = (fn, ms = 0) => { const id = ++timerSeq; timers.set(id, { fn, at: now + Math.max(0, Number(ms) || 0) }); return id; };
  const fakeClearTimeout = id => { timers.delete(id); };
  const settle = async (rounds = 10) => { for (let i = 0; i < rounds; i++) await new Promise(resolve => setImmediate(resolve)); };
  async function advance(ms = 0) {
    const target = now + ms;
    for (let guard = 0; guard < 300; guard++) {
      let nextId = null, nextAt = Infinity;
      for (const [id, timer] of timers) {
        if (timer.at <= target && timer.at < nextAt) { nextAt = timer.at; nextId = id; }
      }
      if (nextId === null) break;
      const timer = timers.get(nextId); timers.delete(nextId);
      now = timer.at;
      timer.fn();
      await settle();
    }
    now = target;
    await settle();
  }
  let refresh;
  const sandbox = { document, window, matchMedia, fetch, AbortController, crypto: { randomUUID: () => 'random-' + (++randomId) }, setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout, setInterval: fn => { refresh = fn; }, console };
  if (options.history) sandbox.history = options.history;
  if (options.EventSource) sandbox.EventSource = options.EventSource;
  vm.runInNewContext(script, sandbox, { filename: 'web/index.html' });
  return {
    elements, posts, settle, advance, refresh, document,
    // Server-side conversation updates are visible independently of receipt polling.
    publish(payload, outcome) {
      const thread = ensureThread(payload.thread_key, payload.text, 'awaiting_clarification');
      thread.project_id = payload.project_id;
      recordEvent(payload, {thread_id:thread.id, ...outcome});
    },
    release: () => { holdReceipts = false; },
    beforeUnload: () => {
      let prevented = false;
      window.events.beforeunload({preventDefault(){ prevented = true; }});
      return prevented;
    },
    confirm: answer => { window.confirm = sandbox.confirm = () => answer; }
  };
}

async function send(page, text) {
  const field = page.elements.get('task-text');
  field.value = text;
  await field.fire('input');
  page.elements.get('new-task-form').fire('submit');
  await page.settle();
}
async function complete(page, ms = 2500) { await page.advance(ms); await page.settle(); }

async function scenario(test, run) {
  const started = performance.now();
  let status = 'failed';
  try {
    await run();
    status = 'passed';
  } finally {
    if (process.env.RUNNER_TEMP) {
      const seconds = (performance.now() - started) / 1000;
      const file = path.join(process.env.RUNNER_TEMP, 'sa-dashboard.jsonl');
      fs.appendFileSync(file, JSON.stringify({test, status, seconds}) + '\n');
    }
  }
}

(async () => {
  await scenario('copy_messages_during_live_updates', async () => {
    const copied = [];
    const selection = {isCollapsed:true, rangeCount:1, getRangeAt:() => ({intersectsNode:() => true})};
    const page = mountDashboard(true, {selection, clipboard:{writeText:async s => copied.push(s)}});
    const get = id => page.elements.get(id);
    const body = get('detail-body');
    await page.settle();
    const prompt = '检查复制\n保留换行';
    await send(page, prompt);
    await body.querySelector('.copy-message').click();
    assert.equal(copied[0], prompt);
    await complete(page);
    const row = body.querySelector('.user');
    selection.isCollapsed = false;
    await page.refresh();
    assert.equal(body.querySelector('.user'), row);
    selection.isCollapsed = true;
    await page.document.fire('selectionchange');
    assert.notEqual(body.querySelector('.user'), row);
    get('task-text').value = '未发送的草稿';
    const button = body.querySelector('.copy-message');
    await button.click();
    assert.equal(button.textContent, '已复制');
    assert.equal(copied[1], prompt);
    assert.equal(get('task-text').value, '未发送的草稿');
    await page.advance(2000);
    assert.equal(button.textContent, '复制');
    get('task-text').value = '';
    await send(page, '查看进度');
    await complete(page);
    await body.querySelectorAll('.copy-message').at(-1).click();
    assert.equal(copied.at(-1), '当前进度：已完成 2/3。');
  });

  await scenario('log_call_process_refresh_and_body_scope', async () => {
    const requests = [];
    const task = 'b'.repeat(32), focus = 'c'.repeat(32);
    const item = {title:'任务执行', status:'started', category:'model', turn:3, step_id:'S02',
      task_id:task, focus_id:focus, attempt:1, at:'2026-01-01'};
    const logData = {fresh:true, identity_bound:true, active:[], projects:[], items:[item]};
    const timelineData = {status:'running', can_export:true, can_read_body:false,
      usage:[], checks:[], items:[{interaction_id:focus, kind:'model.started', status:'started',
        at:item.at, memories:[], content_state:'available'}]};
    const page = mountDashboard(true, {requests,logData,timelineData});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('nav-logs').click();
    assert.ok(contains(get('logs-list'), '执行第 3 轮'));
    assert.ok(contains(get('logs-list'), '步骤 S02'));
    await get('logs-list').querySelector('.log-call').click();
    const scope = '?task_id=' + task + '&focus_id=' + focus;
    assert.equal(requests.at(-1), '/api/timeline' + scope);
    assert.equal(get('timeline-export').href, '/api/timeline/export' + scope);
    assert.ok(contains(get('timeline-summary'), '模型请求已开始，尚未记录最终响应。'));
    assert.equal(get('timeline-list').querySelector('.timeline-body'), null);
    timelineData.can_read_body = true;
    timelineData.items = [{interaction_id:'row-1', kind:'tool.succeeded', at:item.at,
      tool:'read_file', memories:[], content_state:'redacted'}];
    timelineData.next_cursor = 'older';
    await page.advance(4000);
    assert.ok(contains(get('timeline-list'), '读取文件 · 工具调用 · 成功'));
    assert.equal(requests.at(-1), '/api/timeline/row-1/body' + scope);
    assert.ok(contains(get('timeline-list'), '"<synthetic example>"'));
    await page.advance(4000);
    assert.equal(requests.filter(url => url.includes('/body?')).length, 1, 'unchanged metadata reuses the open view');
    await get('timeline-list').querySelector('.timeline-body').click();
    assert.ok(!contains(get('timeline-list'), '"<synthetic example>"'));
    await get('timeline-list').querySelector('.timeline-body').click();
    assert.ok(contains(get('timeline-list'), '"<synthetic example>"'));
    await get('timeline-next').onclick();
    assert.equal(requests.at(-2), '/api/timeline' + scope + '&cursor=older');
    assert.equal(requests.at(-1), '/api/timeline/row-1/body' + scope);
    await get('timeline-close').click();
    item.status = 'succeeded';
    item.actions = [{tool:'read_file',status:'succeeded'}, {tool:'write_file',status:'failed'}];
    await page.advance(4000);
    assert.ok(contains(get('logs-list'), '成功'));
    assert.ok(contains(get('logs-list'), '读取文件（成功） → 写入文件（失败）'));
    await get('logs-list').querySelector('.log-process').click();
    assert.equal(requests.at(-1), '/api/timeline?task_id=' + task);
    await get('timeline-close').click();
    await get('logs-close').click();
    const count = requests.length;
    await page.advance(5000);
    assert.equal(requests.length, count);
  });

  await scenario('automatic_call_inputs_and_outputs', async () => {
    const requests = [], focus = 'd'.repeat(32);
    const item = {title:'任务执行', status:'succeeded', category:'model', focus_id:focus, attempt:2, at:'2026-01-01'};
    const logData = {fresh:true, identity_bound:true, active:[], projects:[], items:[item]};
    const callBodies = {
      first:{messages:['first input']}, error:{error_type:'TimeoutError'}, retry:{messages:['new input']},
      response:{response:{content:'second reply'}}, output:{output:{content:'answer'}},
      args:{arguments:{path:'example.txt'}}, result:{result:'<div>file text</div>'}
    };
    const event = (interaction_id, kind, extra = {}) => ({interaction_id, kind, at:item.at,
      memories:[],content_state:'available',...extra});
    const tool = {tool:'read_file',tool_event_id:'tool1234'};
    const timelineData = {status:'recorded', can_export:false, can_read_body:true, usage:[], checks:[], items:[
      event('result','tool.succeeded',tool), event('args','tool.proposed',tool),
      event('output','model.succeeded'), event('response','attempt.succeeded',{attempt:2}),
      event('retry','attempt.started',{attempt:2}), event('error','attempt.unknown',{attempt:1}),
      event('first','attempt.started',{attempt:1}), event(focus,'model.started')
    ]};
    const page = mountDashboard(true,{requests,logData,timelineData,callBodies});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('nav-logs').click();
    assert.equal(requests.filter(url => url.includes('/body?')).length,0);
    await get('logs-list').querySelector('.log-call').click();
    const list = get('timeline-list');
    assert.deepEqual(list.querySelectorAll('.call-payload').map(pre => JSON.parse(pre.textContent)),Object.values(callBodies));
    assert.ok(contains(list,'所选尝试 · 模型输入'));
    assert.ok(contains(list,'工具 tool1234 · 工具参数'));
    assert.ok(contains(list,'工具 tool1234 · 工具返回结果'));
    assert.ok(requests.filter(url => url.includes('/body?')).every(url => url.endsWith('?focus_id=' + focus)));
    assert.equal(requests.filter(url => url.includes('/body?')).length,7);
    await get('timeline-close').click();
    assert.equal(list.children.length,0);
    await get('logs-close').click();
  });

  await scenario('conversation_updates_before_receipt', async () => {
    const label = 'V2-0123456789';
    const report = {decision:'clarify', clarification_prompt:'通过请回复「确认需求 ' + label + '」。',
      requirement_report:{title:'需求分析报告', label, goal:'导出数据', questions:[],
        requirements:[{id:'REQ01',text:'包含摘要'}], criteria:[]}};
    const history = {state:{}, replaceState(s){ this.state = s; }};
    let feed;
    class Feed extends Element {
      constructor() { super(); feed = this; }
      close() {}
    }
    const page = mountDashboard(true, {history, EventSource:Feed, holdReceipts:true,
      projects:[{id:'p', status:'active', display_name:'项目'}]});
    const body = page.elements.get('detail-body');
    await page.settle();
    const picker = page.elements.get('project-select');
    picker.value = 'p';
    await picker.fire('change');
    await send(page, '导出数据');
    const first = page.posts[0].payload;
    page.publish(first, {decision:'clarify', clarification_prompt:'需要摘要吗？',
      requirement_report:{...report.requirement_report, label:'V1-0123456789', questions:['需要摘要吗？']}});
    await page.refresh();
    assert.ok(contains(body, '需要摘要吗？'), 'show the first question without a receipt or a sidebar click');
    assert.equal(history.state.conversation, 'thread:th-1');
    await send(page, '包含摘要');
    const second = page.posts[1].payload;
    page.publish(second, report);
    feed.events['thread.event']({lastEventId:'1', data:JSON.stringify({thread_id:'th-1'})});
    await page.advance(150);
    assert.equal(body.querySelectorAll('.report-panel').length, 1, 'newest report is actionable');
    assert.equal(body.querySelectorAll('.report-history').length, 1, 'only V1 is historical');
    assert.equal(body.querySelectorAll('.msg-bubble').filter(e => e.textContent === second.text).length, 1);
    assert.ok(!contains(body, '已收到，正在处理…'));
    assert.equal(history.state.receipts, undefined);
    await body.querySelector('.report-submit').click();
    await page.settle();
    assert.equal(page.posts.length, 3);
    const confirm = page.posts[2].payload;
    assert.equal(confirm.text, '确认需求 ' + label);
    assert.equal(confirm.thread_key, first.thread_key);
    assert.equal(confirm.kind, 'comment');
    assert.equal(confirm.project_id, 'p');
  });

  await scenario('task_updates_before_receipt', async () => {
    const history = {state:{conversation:'task-1'}, replaceState(s){ this.state=s; }};
    const page = mountDashboard(true, {history, holdReceipts:true,
      initialTasks:[{id:'task-1', thread_id:'th-1', title:'Test', status:'running'}],
      initialThreads:[{id:'th-1', external_key:'web:x', title:'Test', status:'active', has_tasks:true}]});
    await page.settle();
    await send(page, '查看说明');
    await send(page, '继续说明');
    const [first, second] = page.posts.map(p => p.payload);
    const answer = {decision:'answered', final_answer:'说明内容'};
    for (const mismatch of [{actor:'other'}, {external_id:'manual-other'}, {project_id:'other'}, {repository:'other'}]) {
      page.publish({...first, ...mismatch}, answer);
      await page.refresh();
      assert.equal(history.state.receipts.length, 2);
    }
    page.publish(first, answer);
    await page.refresh();
    assert.equal(history.state.receipts.length, 1);
    assert.equal(history.state.receipts[0].external, second.external_id);
    page.publish(second, {decision:'clarify', clarification_prompt:'需要补充吗？'});
    await page.refresh();
    assert.equal(history.state.receipts, undefined);
    assert.ok(contains(page.elements.get('detail-body'), '需要补充吗？'));
    assert.ok(!contains(page.elements.get('detail-body'), '已收到，正在处理…'));
    assert.equal(history.state.conversation, 'task-1');
  });

  await scenario('stale_conversation_refresh', async () => {
    const history = {state:{conversation:'thread:th-1'}, replaceState(s){ this.state=s; }};
    const options = {history, initialThreads:[
      {id:'th-1', external_key:'web:x', title:'说明', status:'awaiting_clarification', has_tasks:false}]};
    const page = mountDashboard(true, options);
    await page.settle();
    await send(page, '查询进度');
    options.delayThread = true;
    const earlier = page.refresh();
    await page.settle();
    await complete(page);
    const body = page.elements.get('detail-body');
    assert.ok(contains(body, '当前进度：已完成 2/3。'));
    options.resumeThread();
    await earlier;
    assert.ok(contains(body, '当前进度：已完成 2/3。'), 'older poll cannot erase a reply loaded via receipt');
  });

  await scenario('background_question_keeps_current_draft', async () => {
    const history = {state:{}, replaceState(s){ this.state=s; }};
    const page = mountDashboard(true, {history, holdReceipts:true});
    await page.settle();
    await send(page, '同名需求');
    await page.elements.get('new-chat-btn').click();
    await send(page, '同名需求');
    const [first, second] = page.posts.map(p => p.payload);
    page.publish(first, {decision:'clarify', clarification_prompt:'第一个问题'});
    await page.refresh();
    assert.equal(history.state.conversation, 'draft:' + second.thread_key);
    assert.ok(!contains(page.elements.get('detail-body'), '第一个问题'));
    page.publish(second, {decision:'clarify', clarification_prompt:'第二个问题'});
    await page.refresh();
    assert.ok(contains(page.elements.get('detail-body'), '第二个问题'));
    assert.equal(history.state.receipts.length, 1);
    assert.equal(history.state.receipts[0].external, first.external_id);
  });

  await scenario('published_question_after_reload', async () => {
    for (const review of [false, true]) {
      const history = {state:{}, replaceState(s){ this.state=s; }};
      const options = {history, review, receipts:new Map(), holdReceipts:true};
      const page = mountDashboard(true, options);
      await page.settle();
      await send(page, '恢复对话');
      await page.advance(500);
      const {payload} = page.posts[0];
      const restored = mountDashboard(true, {...options,
        initialThreads:[{id:'th-1', external_key:payload.thread_key, title:'恢复对话',
          status:'awaiting_clarification', has_tasks:false}],
        initialEvents:[{...payload, payload:JSON.stringify(payload), thread_id:'th-1', seq:1,
          decision:'clarify', clarification_prompt:'请确认范围'}]});
      await restored.settle();
      await restored.advance(500);
      assert.equal(restored.posts.length, 0);
      if (review) {
        assert.equal(history.state.receipts?.length, 1);
        assert.match(restored.elements.get('submit-feedback').textContent, /待核实/);
      } else {
        assert.equal(history.state.receipts, undefined);
        assert.ok(contains(restored.elements.get('detail-body'), '请确认范围'));
      }
    }
  });

  await scenario('stream_recovery', async () => {
    const sources = [];
    class Feed extends Element {
      static CLOSED = 2;
      readyState = 0;
      constructor(url) { super(); this.url = url; sources.push(this); }
      close() { this.closed = true; }
      emit(name, id, data) {
        this.events[name]({lastEventId:id, data:JSON.stringify({thread_id:'th-1', ...data})});
      }
    }
    const history = { state:{conversation:'task-1'}, replaceState(state) { this.state = state; } };
    const page = mountDashboard(true, { EventSource:Feed, history,
      initialTasks:[{id:'task-1', thread_id:'th-1', title:'Test', status:'running'}],
      initialThreads:[{id:'th-1', external_key:'web:x', title:'Test', status:'active', has_tasks:true}] });
    await page.settle();
    const feed = sources[0], body = page.elements.get('detail-body');
    assert.equal(feed.url, '/api/threads/th-1/stream');
    feed.onopen();
    const snap = label => ({thread:{id:'th-1'}, jobs:[{id:'job', label, status:'running'}]});
    feed.emit('snapshot', '9007199254740992', snap('initial'));
    feed.onerror();
    assert.equal(page.elements.get('stream-badge').textContent, '流重连中');
    feed.onopen();
    assert.equal(page.elements.get('stream-badge').textContent, '实时流');
    const output = line => ({payload:{job_id:'job', line}});
    feed.emit('job.output', '9007199254740993', output('current'));
    feed.emit('job.output', '9007199254740993', output('duplicate'));
    feed.emit('job.output', '9007199254740992', output('older'));
    await page.advance(100);
    assert.equal(sources.length, 1);
    assert.ok(body.querySelectorAll('.details').some(list => list.children.some(c => c.textContent.endsWith(' · current'))));
    feed.emit('snapshot', '1', snap('reset'));
    assert.ok(contains(body, 'reset') && !contains(body, 'initial'));
    await page.elements.get('new-chat-btn').click();
    assert.ok(feed.closed);
    feed.emit('snapshot', '2', snap('stale'));
    assert.ok(!contains(body, 'stale'));
    assert.ok(page.elements.get('stream-badge').hidden);
  });

  // 1. Immediate acknowledgement, non-blocking composer, ordered follow-up while processing.
  await scenario('async_intake', async () => {
    const page = mountDashboard(true, { holdReceipts: true });
    await page.settle();
    const field = page.elements.get('task-text');
    const button = page.elements.get('submit-task');
    const form = page.elements.get('new-task-form');
    field.value = '运行测试样例';
    await field.fire('input');
    form.fire('submit');
    assert.equal(field.value, '', 'composer clears immediately without waiting for routing');
    assert.match(page.elements.get('submit-feedback').textContent, /已收到，正在处理/);
    assert.ok(contains(page.elements.get('detail-body'), '已收到，正在处理…'), 'optimistic user bubble and acknowledgement render at once');
    assert.ok(contains(page.elements.get('detail-body'), '运行测试样例'));
    assert.equal(page.posts.length, 1);
    assert.equal(page.posts[0].headers['X-Super-Agent-Async'], '1');
    assert.ok(page.posts[0].payload.thread_key.startsWith('web:'));
    await page.settle();
    assert.equal(button.textContent, '发送');
    await complete(page, 120000);
    assert.equal(page.posts.length, 1, 'a slow background route never resubmits the message');
    assert.equal(field.value, '', 'a long-running route does not restore submitted text');
    assert.equal(button.textContent, '发送', 'a long-running route does not lock the send button');
    assert.match(page.elements.get('submit-feedback').textContent, /已收到，正在处理/);
    assert.doesNotMatch(page.elements.get('submit-feedback').textContent, /等待受理|等待处理结果|请勿重复发送/);
    field.value = '补充一条说明';
    await field.fire('input');
    assert.equal(button.disabled, false, 'composer stays usable while the first message is processing');
    form.fire('submit');
    await page.settle();
    assert.equal(page.posts.length, 2, 'second message is sent immediately');
    assert.equal(page.posts[1].payload.thread_key, page.posts[0].payload.thread_key);
    assert.equal(page.posts[1].payload.kind, 'comment');
    assert.match(page.elements.get('submit-feedback').textContent, /已收到 2 条消息，正在处理/);
    page.release();
    await complete(page, 4000);
    assert.equal(page.elements.get('submit-error').hidden, true);
    assert.equal(page.elements.get('chat-title').textContent, '运行测试样例');
    assert.equal(page.elements.get('chat-status').textContent, '排队中');
    assert.ok(contains(page.elements.get('detail-body'), '运行测试样例'));
    assert.ok(contains(page.elements.get('detail-body'), '补充一条说明'));
    assert.ok(!contains(page.elements.get('detail-body'), '已收到，正在处理…'), 'pending bubbles are replaced by persisted events');
    assert.match(page.elements.get('submit-feedback').textContent, /已记录补充要求/);
  });

  // 2. Synchronous (immediate) final result is still handled.
  await scenario('immediate_receipt', async () => {
    const page = mountDashboard(true);
    await page.settle();
    await send(page, '默认任务');
    await complete(page, 2500);
    assert.equal(page.elements.get('chat-title').textContent, '默认任务');
    assert.equal(page.elements.get('chat-status').textContent, '排队中');
    assert.match(page.elements.get('submit-feedback').textContent, /已发送：/);
  });

  await scenario('timeline', async () => {
    const page = mountDashboard(true);
    const get = id => page.elements.get(id);
    await page.settle();
    await send(page, '检查时间线');
    await complete(page, 2500);
    assert.equal(get('open-timeline').hidden, false);
    await get('open-timeline').click();
    assert.equal(get('timeline-panel').open, true);
    assert.ok(contains(get('timeline-summary'), '执行中 · 指令已应用'));
    assert.ok(contains(get('timeline-summary'), 'executor / complete · 1 次请求 · 2 次尝试 · 已确认 9 Token · 1 次用量未知'));
    assert.equal(get('timeline-export').hidden, true);
    assert.ok(contains(get('timeline-list'), '模型请求'));
    await get('timeline-list').querySelector('.timeline-body').click();
    assert.ok(contains(get('timeline-list'), '"<synthetic example>"'));
    await get('timeline-next').onclick();
    assert.ok(contains(get('timeline-list'), '正文已过期'));
    assert.equal(get('timeline-list').querySelector('.timeline-body'), null);
    await get('timeline-back').click();
    assert.ok(contains(get('timeline-list'), '模型请求'));
    await get('timeline-close').click();
    assert.equal(get('timeline-list').children.length, 0);
  });

  // 3. Follow-up in an active conversation uses the same thread and shows answers.
  await scenario('task_card_stays_with_trigger', async () => {
    const history = { state:{conversation:'task-1'}, replaceState(state) { this.state = state; } };
    const options = { history, receipts:new Map(), holdReceipts:true,
      initialThreads:[{id:'th-1', external_key:'web:task-1', title:'原对话', status:'active', has_tasks:true}],
      initialTasks:[{id:'task-1', event_id:'ev-2', thread_id:'th-1', title:'原任务', status:'ready_for_review'}],
      initialEvents:[
        {seq:1, thread_id:'th-1', text:'原要求', decision:'clarify', clarification_prompt:'原需求报告'},
        {seq:2, thread_id:'th-1', text:'确认原要求', decision:'accepted', task_id:'task-1'}
      ]
    };
    const page = mountDashboard(true, options);
    await page.settle();
    const body = page.elements.get('detail-body');
    const order = (detail = body) => detail.children.map(row => row.querySelector('.exec-details')
      ? '任务卡' : row.querySelector('.msg-bubble').textContent);
    const initial = ['原要求', '原需求报告', '确认原要求', '任务卡'];
    assert.deepEqual(order(), initial);
    await send(page, '追加要求');
    assert.deepEqual(order(), [...initial, '追加要求', '已收到，正在处理…']);
    const restored = mountDashboard(true, { ...options, history:{ ...history } });
    const transcript = restored.elements.get('transcript');
    transcript.scrollHeight = 1200;
    await restored.settle();
    assert.deepEqual(order(restored.elements.get('detail-body')),
      [...initial, '正在核对此前发送的消息…', '已收到，正在处理…']);
    assert.equal(transcript.scrollTop, transcript.scrollHeight);
    assert.equal(restored.posts.length, 0);
    await send(page, '查询进度');
    await complete(page);
    assert.deepEqual(order(), [...initial, '追加要求', '已收到，正在处理…', '查询进度', '已收到，正在处理…']);
    page.release();
    await complete(page);
    assert.deepEqual(order(), [...initial, '追加要求', '查询进度', '当前进度：已完成 2/3。']);
    const clarified = mountDashboard(true, { ...options, initialEvents:[...options.initialEvents,
      {seq:3, thread_id:'th-1', text:'新要求', decision:'clarify', clarification_prompt:'新报告'}] });
    await clarified.settle();
    assert.deepEqual(order(clarified.elements.get('detail-body')), [...initial, '新要求', '新报告']);
  });

  await scenario('active_followup', async () => {
    const page = mountDashboard(true, { initialTasks: [{ id: 'task-1', thread_id: 'th-1', thread_title: '默认任务', title: '默认任务', actor: 'local-user', status: 'ready_for_review' }], initialThreads: [{ id: 'th-1', external_key: 'web:task-1', title: '默认任务', status: 'active', has_tasks: true }] });
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    await page.settle();
    await send(page, '查询当前进度');
    assert.ok(contains(page.elements.get('detail-body').children.at(-1), '已收到，正在处理…'));
    assert.ok(contains(page.elements.get('detail-body'), '已收到，正在处理…'));
    await complete(page, 2500);
    assert.equal(page.posts.length, 1);
    assert.equal(page.posts[0].payload.kind, 'comment');
    assert.equal(page.posts[0].payload.thread_key, 'web:task-1');
    assert.match(page.elements.get('submit-feedback').textContent, /已答复/);
    assert.ok(contains(page.elements.get('detail-body'), '当前进度：已完成 2/3。'));
    assert.ok(contains(page.elements.get('detail-body').children.at(-1), '当前进度：已完成 2/3。'));
  });

  await scenario('requirement_cards', async () => {
    const label = 'V3-0123456789';
    function mountReport(questions, options = {}) {
      const report = {title:'需求分析报告', label, goal:'导出数据', current:'已有数据', scope:'本地', delivery:'文件',
        questions, requirements:[{id:'REQ01',text:'选择格式'},{id:'REQ02',text:'包含摘要'}],
        criteria:[{id:'AC01',requirement:'REQ01',method:'test',verify:'点击导出',expected:'可以打开文件'}]};
      const text = '需求分析报告 ' + label + (questions.length ? '' : '\n通过请回复「确认需求 ' + label + '」。');
      const ev = {thread_id:'th-1',actor:'local-user',source:'manual',decision:'clarify', ...options.origin,
        text:'导出',clarification_prompt:text,requirement_report:report};
      return mountDashboard(true, {...options,history:{state:{conversation:'task-1'},replaceState(s){ this.state=s; }},
        initialThreads:[{id:'th-1', external_key:'web:card', title:'导出', status:'awaiting_clarification', has_tasks:true}],
        initialTasks:[{id:'task-1',thread_id:'th-1',actor:'local-user',status:'ready_for_review',event_id:'ev-1',
          project_id:options.projects?.[0].id}],
        initialEvents:[{seq:1,thread_id:'th-1',task_id:'task-1',decision:'accepted',text:'原任务'},
          {...ev,seq:2}, {...ev,seq:3}]});
    }
    const page = mountReport(['输出格式？【可选：表格｜文本｜自定义】','输入标题。','保留全部列，还是仅保留选中列？']);
    await page.settle();
    const body = page.elements.get('detail-body');
    assert.equal(body.querySelectorAll('.report-panel').length, 1);
    assert.equal(body.querySelectorAll('.report-history').length, 1);
    const panel = body.querySelector('.report-panel');
    assert.ok(contains(panel, '可以打开文件'));
    const button = panel.querySelector('.report-submit');
    const cards = panel.querySelectorAll('.report-item');
    const checks = panel.querySelectorAll('.report-check');
    const field = page.elements.get('task-text');
    field.value = '已有草稿';
    assert.equal(cards.length, 3);
    const prev = panel.querySelector('.report-prev');
    const next = panel.querySelector('.report-next');
    const pages = panel.querySelectorAll('.report-page');
    function visible(index) {
      assert.deepEqual(cards.map(c => c.hidden), cards.map((_,i) => i !== index));
      assert.equal(pages[index]['aria-current'], 'step');
      assert.equal(prev.disabled, index === 0);
      assert.equal(next.disabled, index === cards.length - 1);
    }
    visible(0);
    assert.equal(cards[0].querySelectorAll('.report-radio').length, 3);
    assert.ok(button.disabled);
    async function choose(card, i) {
      assert.equal(card.hidden, false);
      const radio = card.querySelectorAll('.report-radio')[i];
      radio.checked = true;
      await radio.click();
    }
    await choose(cards[0], 1);
    visible(1);
    await prev.click();
    await choose(cards[0], 1);
    visible(1);
    assert.match(pages[0]['aria-label'], /已回答/);
    await pages[2].click();
    visible(2);
    await choose(cards[2], 1);
    assert.equal(page.posts.length, 0, 'a skipped question blocks sending');
    assert.ok(button.disabled);
    visible(1);
    const custom = cards[1].querySelector('.report-input');
    custom.value = '月报';
    await custom.fire('input');
    visible(1);
    assert.equal(page.posts.length, 0, 'free typing does not send');
    await next.click();
    visible(2);
    await prev.click();
    assert.equal(custom.value, '月报');
    checks[1].checked = false;
    await checks[1].fire('change');
    assert.equal(button.disabled, false);
    assert.equal(page.posts.length, 0);
    assert.equal(field.value, '已有草稿');
    await pages[0].click();
    visible(0);
    await choose(cards[0], 2);
    visible(0);
    assert.ok(button.disabled, 'empty custom answers are not complete');
    const other = cards[0].querySelector('.report-input');
    other.value = '图片';
    await other.fire('input');
    visible(0);
    assert.equal(page.posts.length, 0, 'custom input waits for completion');
    await button.click();
    await button.click();
    await page.settle();
    assert.equal(page.posts.length, 1);
    const sent = page.posts[0].payload;
    assert.equal(sent.kind, 'comment');
    assert.equal(sent.thread_key, 'web:card');
    assert.equal(sent.text.split(label).length, 2);
    assert.match(sent.text, /输出格式？　图片/);
    assert.match(sent.text, /月报/);
    assert.match(sent.text, /　仅保留选中列/);
    assert.match(sent.text, /REQ02 包含摘要/);
    assert.doesNotMatch(sent.text, /已有草稿|输出格式？　文本/);
    assert.equal(field.value, '已有草稿');

    const earlier = mountReport(['保留几天？建议保留七天。', '启用导出，还是关闭？ 如果启用，应用默认格式，还是选择格式？']);
    await earlier.settle();
    const form = earlier.elements.get('detail-body').querySelector('.report-panel');
    const prompts = form.querySelectorAll('.report-item');
    assert.equal(prompts.length, 3);
    assert.ok(contains(prompts[2], '应用默认格式'));
    assert.ok(contains(prompts[2], '不适用'));
    await choose(prompts[0], 0);
    await choose(prompts[1], 1);
    assert.equal(earlier.posts.length, 0);
    await choose(prompts[2], 2);
    await earlier.settle();
    assert.equal(earlier.elements.get('task-text').value, '');
    assert.equal(earlier.posts.length, 1);
    const composed = earlier.posts[0].payload.text;
    assert.match(composed, /采用建议（建议保留七天。）/);
    assert.match(composed, /　关闭/);
    assert.match(composed, /　不适用/);

    const single = mountReport(['是否导出？']);
    await single.settle();
    const only = single.elements.get('detail-body').querySelector('.report-panel');
    assert.equal(only.querySelector('.report-nav'), null);
    assert.equal(only.querySelector('.report-item').hidden, false);
    await choose(only.querySelector('.report-item'), 0);
    await single.settle();
    assert.equal(single.posts.length, 1);
    assert.match(single.posts[0].payload.text, /是否导出？　是/);

    const retry = mountReport(['是否导出？'], {refuseOnce:true,
      projects:[{id:'proj-a',display_name:'项目 A',status:'active'}]});
    await retry.settle();
    const retryCard = retry.elements.get('detail-body').querySelector('.report-item');
    await choose(retryCard, 0);
    await retry.settle();
    assert.match(retry.elements.get('submit-error').textContent, /HTTP 400/);
    assert.match(retry.elements.get('task-text').value, /是否导出？　是/);
    assert.equal(retry.posts.length, 0);
    await choose(retryCard, 1);
    await retry.settle();
    assert.equal(retry.posts.length, 1);
    assert.equal(retry.posts[0].payload.project_id, 'proj-a');
    assert.match(retry.posts[0].payload.text, /是否导出？　否/);
    assert.equal(retry.elements.get('task-text').value, '');

    const typed = mountReport(['是否导出？']);
    await typed.settle();
    const card = typed.elements.get('detail-body').querySelector('.report-item');
    await choose(card, 2);
    const input = card.querySelector('.report-input');
    input.value = '导出一部分';
    await input.fire('input');
    const enter = overrides => input.events.keydown({key:'Enter',preventDefault(){},...overrides});
    enter({isComposing:true});
    enter({shiftKey:true});
    assert.equal(typed.posts.length, 0);
    enter();
    await typed.settle();
    assert.equal(typed.posts.length, 1);
    assert.match(typed.posts[0].payload.text, /导出一部分/);

    const limited = mountReport(['请输入标题。']);
    await limited.settle();
    const limitedForm = limited.elements.get('detail-body').querySelector('.report-panel');
    const longAnswer = limitedForm.querySelector('.report-input');
    longAnswer.value = '字'.repeat(12000);
    await longAnswer.fire('input');
    await limitedForm.querySelector('.report-submit').click();
    assert.equal(limited.posts.length, 0);
    assert.match(limitedForm.querySelector('.report-hint').textContent, /超过消息长度/);
    longAnswer.value = '月报';
    await longAnswer.fire('input');
    for (const check of limitedForm.querySelectorAll('.report-check')) {
      check.checked = false;
      await check.fire('change');
    }
    longAnswer.events.keydown({key:'Enter', preventDefault(){}});
    assert.equal(limited.posts.length, 0, 'empty scope must not send');

    const ready = mountReport([], {origin:{actor:'feishu:ou_owner',source:'feishu',report_owner:'local-user'}});
    await ready.settle();
    const review = ready.elements.get('detail-body').querySelector('.report-panel');
    const confirm = review.querySelector('.report-submit');
    const include = review.querySelector('.report-check');
    include.checked = false;
    await include.fire('change');
    await confirm.click();
    assert.equal(ready.posts.length, 0, 'a changed scope requires a new report');
    include.checked = true;
    await include.fire('change');
    await confirm.click();
    assert.equal(ready.posts.length, 0, 'confirmation never overwrites a draft');
    ready.elements.get('task-text').value = '';
    await confirm.click();
    await ready.settle();
    assert.equal(ready.posts[0].payload.text, '确认需求 ' + label);
    assert.equal(ready.posts[0].payload.actor, 'local-user');
    assert.equal(ready.posts[0].payload.source, 'manual');
    assert.equal(ready.posts[0].payload.kind, 'comment');
    assert.equal(ready.posts[0].payload.thread_key, 'web:card');

    const stale = mountReport([]);
    await stale.settle();
    const oldButton = stale.elements.get('detail-body').querySelector('.report-submit');
    await stale.elements.get('new-chat-btn').click();
    await oldButton.click();
    assert.equal(stale.posts.length, 0, 'a delayed confirmation cannot become a new issue');
  });

  // 4. Clarification flow: clarify, answer, task created, history preserved.
  await scenario('clarification', async () => {
    const copied = [];
    const page = mountDashboard(true, { clarifyFirst: true, clipboard:{writeText:async s => copied.push(s)} });
    await page.settle();
    await send(page, '测试');
    await complete(page, 2500);
    assert.equal(page.elements.get('chat-status').textContent, '待补充');
    assert.ok(contains(page.elements.get('detail-body'), '请补充需要测试的功能和预期结果。'));
    assert.match(page.elements.get('submit-feedback').textContent, /等待你补充信息/);
    await page.elements.get('detail-body').querySelector('.assistant').querySelector('.copy-message').click();
    assert.equal(copied[0], '请补充需要测试的功能和预期结果。');
    await send(page, '请测试 CSV 导出。');
    assert.equal(page.posts[1].payload.kind, 'comment');
    assert.equal(page.posts[1].payload.thread_key, page.posts[0].payload.thread_key);
    await complete(page, 2500);
    assert.equal(page.elements.get('chat-status').textContent, '排队中');
    assert.ok(contains(page.elements.get('detail-body'), '请补充需要测试的功能和预期结果。'));
    assert.equal(page.elements.get('task-list').children.length, 1);
  });

  await scenario('analysis_failure', async () => {
    const requests = [];
    const page = mountDashboard(true, { analysisFailure: true, requests });
    const get = id => page.elements.get(id);
    await page.settle();
    await send(page, '实现导出功能');
    await complete(page, 2500);
    assert.equal(get('chat-status').textContent, '分析受阻');
    assert.ok(contains(get('task-list'), '分析受阻'));
    assert.ok(contains(get('detail-body'), '分析受阻'));
    assert.ok(!contains(get('detail-body'), '待补充'));
    assert.match(get('submit-feedback').textContent, /分析受阻/);
    assert.match(get('task-text').placeholder, /重发/);
    assert.equal(get('waiting-count').textContent, '1');
    await get('detail-body').querySelector('.log-link').click();
    assert.ok(requests.some(url => url.startsWith('/api/logs?') && url.includes('event_id=ev-')));
    assert.ok(contains(get('logs-list'), 'HTTP 402'));
    assert.ok(contains(get('logs-list'), '建议 · 检查账户余额。'));
    await get('logs-close').click();
    const reuse = get('detail-body').querySelectorAll('.chip-btn').find(b => b.textContent === '填入原消息');
    await reuse.click();
    assert.equal(get('task-text').value, '实现导出功能');
    get('task-text').value = '还在编辑';
    await reuse.click();
    assert.equal(get('task-text').value, '还在编辑');
    assert.equal(page.posts.length, 1);
  });

  // 5. Lost POST response is recovered through the receipt endpoint without resending.
  await scenario('lost_response', async () => {
    const page = mountDashboard(true, { disconnectOnce: true, holdReceipts: true });
    await page.settle();
    await send(page, '网络中断测试');
    assert.equal(page.posts.length, 1);
    assert.match(page.elements.get('submit-feedback').textContent, /已收到，正在处理/);
    page.release();
    await complete(page, 3000);
    assert.equal(page.posts.length, 1, 'recovery must not post the message twice');
    assert.equal(page.elements.get('submit-error').hidden, true);
    assert.equal(page.elements.get('chat-status').textContent, '排队中');
    assert.equal(page.elements.get('chat-title').textContent, '网络中断测试');
  });

  await scenario('pending_reload', async () => {
    const history = {state:null, replaceState(state) { this.state = state; }};
    const receipts = new Map();
    const first = mountDashboard(true, {history, receipts, holdReceipts:true});
    await first.settle();
    await send(first, 'private synthetic input');
    const saved = JSON.stringify(history.state);
    assert.doesNotMatch(saved, /private synthetic input|payload|token|text/);
    assert.equal(history.state.receipts[0].receipt, 'receipt-1');
    for (const id of ['receipt-1', 'missing', '']) {
      receipts.get('receipt-1').completed = false; // rebuild the mock server's task list for each mount
      history.state = JSON.parse(saved);
      history.state.receipts[0].receipt = id;
      const requests = [];
      const restored = mountDashboard(true, {history, receipts, requests});
      await restored.settle();
      await restored.advance(1000);
      const reads = requests.filter(u => u.startsWith('/api/receipts'));
      assert.ok(reads.length);
      assert.equal(reads.length, id === 'missing' ? 2 : 1);
      assert.match(reads[0], id ? /receipts\// : /external_id=manual-/);
      assert.ok(reads.every(u => u.includes('actor=local-user') && u.includes('thread_key=web')));
      assert.ok(!requests.includes('/api/events'));
      assert.equal(restored.posts.length, 0);
      assert.equal(history.state.receipts, undefined);
      assert.equal(restored.elements.get('chat-title').textContent, 'private synthetic input');
    }
    for (const authed of [false, true]) {
      history.state = JSON.parse(saved);
      const requests = [];
      const other = mountDashboard(authed, {history, receipts, requests, actors:['another']});
      await other.settle();
      await other.advance(1000);
      assert.ok(!requests.some(u => u.startsWith('/api/receipts')));
      assert.equal(history.state.receipts, undefined);
    }
    history.state = JSON.parse(saved);
    const check = mountDashboard(true, {history, receipts, review:true});
    await check.settle();
    await check.advance(20000);
    assert.equal(check.posts.length, 0);
    assert.equal(history.state.receipts.length, 1);
    assert.match(check.elements.get('submit-feedback').textContent, /待核实/);
    assert.equal(check.elements.get('task-text').value, '');
  });

  await scenario('pending_chat_selection_survives_reload', async () => {
    const history = {state:null, replaceState(state) { this.state = state; }};
    const options = {history, receipts:new Map(), holdReceipts:true};
    const page = mountDashboard(true, options);
    await page.settle();
    await send(page, '第一次请求');
    await page.elements.get('new-chat-btn').click();
    await send(page, '单独的新请求');
    const rows = page.elements.get('task-list').querySelectorAll('.conv-item');
    assert.equal(rows.length, 2);
    await rows.find(row => contains(row, '第一次请求')).click();
    const restored = mountDashboard(true, options);
    await restored.settle();
    const list = restored.elements.get('task-list');
    assert.equal(list.children.length, 2);
    assert.equal(list.querySelectorAll('.conv-item')[0]['aria-current'], 'true');
    assert.doesNotMatch(JSON.stringify(history.state), /第一次请求|单独的新请求/);
    await restored.elements.get('new-chat-btn').click();
    const blank = mountDashboard(true, options);
    await blank.settle();
    assert.equal(blank.elements.get('chat-title').textContent, '新对话');
    assert.equal(blank.posts.length, 0);
  });

  // 6. Rejected message shows the error and restores the composer text.
  await scenario('rejected_message', async () => {
    const page = mountDashboard(true, { rejectText: '禁止' });
    await page.settle();
    const field = page.elements.get('task-text');
    await send(page, '禁止操作');
    await complete(page, 2500);
    assert.match(page.elements.get('submit-error').textContent, /被拒绝/);
    assert.equal(field.value, '禁止操作');
    assert.equal(page.posts.length, 1);
  });

  // 7. Rounds, history state and sidebar deletion.
  await scenario('history_deletion', async () => {
    const history = { state: null, replaceState(state) { this.state = state; } };
    const page = mountDashboard(true, { rounds: true, history });
    await page.settle();
    await send(page, 'Original');
    await complete(page, 2500);
    await send(page, 'Second goal');
    await complete(page, 2500);
    const picker = page.elements.get('round-picker');
    assert.equal(page.elements.get('task-list').children.length, 1);
    assert.equal(page.elements.get('chat-title').textContent, 'Original');
    assert.equal(picker.options.length, 2);
    assert.equal(picker.value, 'task-2');
    const restored = mountDashboard(true, { rounds: true, history, initialTasks: [{ id: 'task-2', thread_id: 'th-1', thread_title: 'Original', title: 'Second goal', status: 'blocked' }], initialThreads: [{ id: 'th-1', external_key: 'web:x', title: 'Original', status: 'active', has_tasks: true }] });
    await restored.settle();
    assert.equal(restored.elements.get('chat-title').textContent, 'Original');
    picker.value = 'task-1';
    await picker.fire('change');
    await page.settle();
    const rows = page.elements.get('detail-body').children;
    assert.ok(contains(rows[0], 'Original'));
    assert.ok(rows[1].querySelector('.exec-details'));
    assert.ok(contains(rows.at(-1), 'Second goal'));
    await send(page, 'Third goal');
    await complete(page, 2500);
    assert.equal(page.posts[2].payload.thread_key, page.posts[1].payload.thread_key);
    await page.elements.get('new-chat-btn').click();
    assert.equal(history.state.conversation, null);
    await send(page, 'Other conversation');
    await complete(page, 2500);
    assert.equal(page.posts[3].payload.kind, 'issue');
    assert.equal(page.elements.get('task-list').children.length, 2);
    page.confirm(false);
    await page.elements.get('task-list').querySelector('.conv-delete').click();
    page.confirm(true);
    await page.elements.get('task-list').querySelector('.conv-delete').click();
    await page.settle();
    assert.equal(page.posts.at(-1).url, '/api/sidebar/delete');
    assert.equal(page.posts.at(-1).payload.kind, 'conversation');
    assert.equal(page.elements.get('task-list').children.length, 1);
  });

  // 8. Review/delivery controls and pause/resume.
  await scenario('blocked_step_snapshot', async () => {
    const page = mountDashboard(true, {initialTasks:[{
      id:'reviewed', actor:'local-user', project_id:'demo', thread_id:'one', title:'Review', status:'blocked',
      result:JSON.stringify({snapshot_id:'snap-v2-example', snapshot_sha256:'snapshot-digest', mode:'direct_model',
        block_reason:'required cases did not pass', rechecks:[{id:'first', digest:'snapshot-digest',
          step_id:'S01', status:'step_passed', total:1, passed:1}]})
    }]});
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    await page.settle();
    const body = page.elements.get('detail-body');
    assert.ok(contains(body, '独立复验 · 本步骤通过，尚未完成交付 · 1/1 项通过'));
    assert.ok(contains(body, '复验通过后自动继续剩余步骤并进行最终验收。保留原执行书、已完成的工作和失败记录。'));
    assert.ok(!contains(body, '只检查原快照，消耗验收额度。不会启动开发或自动验收。'));
    const button = body.querySelector('.delivery-actions').children[0];
    assert.equal(button.textContent, '复验原快照');
    page.confirm(true);
    await button.click();
    await page.settle();
    assert.equal(page.posts.length, 1);
    assert.equal(page.posts[0].payload.action, 'recheck');
    assert.equal(page.posts[0].payload.digest, 'snapshot-digest');
  });

  await scenario('queued_after_recheck', async () => {
    const page = mountDashboard(true, {initialTasks:[{
      id:'queued', actor:'local-user', project_id:'demo', thread_id:'one', title:'Review', status:'queued',
      result:JSON.stringify({snapshot_id:'snap-v2-example', snapshot_sha256:'snapshot-digest', mode:'direct_model',
        rechecks:[{id:'first', digest:'snapshot-digest', step_id:'S01', status:'step_passed',
          continuation:'queued', total:1, passed:1}]})
    }]});
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    await page.settle();
    const body = page.elements.get('detail-body');
    assert.ok(contains(body, '独立复验 · 本步骤通过，已排队续跑 · 1/1 项通过'));
    assert.ok(!contains(body, '复验原快照'));
  });

  await scenario('snapshot_recheck_findings', async () => {
    const page = mountDashboard(true, {initialTasks:[{
      id:'reviewed', actor:'local-user', project_id:'demo', thread_id:'one', title:'Review', status:'blocked',
      result:JSON.stringify({snapshot_id:'snap-v2-example', snapshot_sha256:'snapshot-digest', mode:'direct_model',
        verification_step:'S01', rechecks:[{id:'first', digest:'snapshot-digest', step_id:'S01',
          status:'step_failed', total:1, passed:0, findings:[
            {case_id:'TC01', kind:'product', reason:'未找到要求的按钮'}]}]})
    }]});
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    await page.settle();
    const body = page.elements.get('detail-body');
    assert.ok(contains(body, 'TC01 · 未找到要求的按钮'));
    assert.ok(contains(body, '原快照不符合已确认的条件。请继续开发并提交修正后的页面或文件，复验不会改动原快照。'));
  });

  await scenario('snapshot_recheck', async () => {
    const page = mountDashboard(true, {initialTasks:[{
      id:'reviewed', actor:'local-user', project_id:'demo', thread_id:'one', title:'Review', status:'blocked',
      result:JSON.stringify({snapshot_id:'snap-v2-example', snapshot_sha256:'snapshot-digest', mode:'direct_model',
        block_reason:'evaluator_review_failed', rechecks:[{id:'first', digest:'snapshot-digest', status:'unavailable'}],
        review_summary:{automation:{stop:'stalled',rounds:[
          {stage:'initial', executed:['functional_AC01','functional_AC02'], judged:['AC01','AC02'], reused:[], pending:['AC01']},
          {stage:'incremental', executed:['functional_AC01'], judged:['AC01'], reused:['AC02'], pending:['AC01']},
          {stage:'incremental', executed:['functional_AC01'], judged:['AC01'], reused:['AC02'], pending:['AC01']}]},
          failures:[{id:'AC01', failure_kind:'test_script', actual:'bad fixture', fix:'replace fixture'}]}})
    }]});
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    await page.settle();
    const body = page.elements.get('detail-body');
    assert.ok(contains(body, 'AC01 · 验收脚本缺陷'));
    assert.ok(contains(body, '自动验收记录（3 轮） · 省去 2 次重复判定'));
    assert.ok(contains(body, '连续两轮没有新增通过项，已停止自动复验。'));
    assert.ok(contains(body, '增量复验 · 运行 1 项检查 · 模型判定 1 项 · 复用 1 项 · 待解决 AC01'));
    assert.ok(!contains(body, '验收通过'));
    const button = () => body.querySelector('.delivery-actions').children[0];
    assert.equal(button().textContent, '重新验收');
    page.confirm(false);
    await button().click();
    assert.equal(page.posts.length, 0);
    page.confirm(true);
    await button().click();
    await page.settle();
    assert.equal(page.posts.length, 1);
    assert.equal(page.posts[0].url, '/api/tasks/reviewed/delivery');
    assert.equal(page.posts[0].payload.action, 'recheck');
    assert.equal(page.posts[0].payload.previous, 'first');
    assert.equal(button().disabled, true);
    assert.equal(button().textContent, '复验进行中…');
  });
  await scenario('review_delivery', async () => {
    const page = mountDashboard(true, { actors: ['other-user', 'local-user'], initialTasks: [{
      id: 'reviewed', actor: 'local-user', thread_id: 'one', title: 'Review', status: 'ready_for_review',
      result: JSON.stringify({ snapshot_id: 'snap', snapshot_sha256: 'snapshot-digest', delivery_archive: { files: 1 },
        changed_files:['web.py'],summary:'更新登录校验',review_summary:{counts:{passed:3,failed:0,unverified:0}} })
    }] });
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    await page.settle();
    const bar = page.elements.get('detail-body').querySelector('.delivery-actions');
    const card = page.elements.get('detail-body').querySelector('.outcome-card');
    assert.ok(contains(card,'验收项 3/3 通过'));
    assert.ok(contains(card,'变更 1 个文件'));
    assert.equal(card.querySelector('.technical-output').open,false);
    assert.equal(card.querySelector('.delivery-more').open,false);
    assert.deepEqual(bar.children.map(b => b.textContent),['运行预览','查看变更','要求修改','验收通过']);
    const btn = label => card.querySelectorAll('.btn').find(b => b.textContent === label);
    await btn('查看文件').click();
    assert.equal(page.elements.get('review').open, true);
    assert.equal(page.elements.get('review-panel').children.at(-1).textContent, '<script>untrusted file</script>');
    await page.elements.get('review-close').click();
    await btn('要求修改').click();
    assert.equal(page.elements.get('task-text').value,'');
    assert.equal(page.elements.get('revision-note').hidden,false);
    assert.ok(contains(page.elements.get('revision-note'),'修改本轮交付 · Review') ||
      page.elements.get('revision-label').textContent.includes('Review'));
    await page.elements.get('revision-cancel').click();
    assert.equal(page.elements.get('revision-note').hidden,true);
    page.confirm(false);
    await btn('验收通过').click();
    assert.equal(page.posts.filter(post => post.url === '/api/events').length, 0);
    page.confirm(true);
    await btn('验收通过').click();
    await page.settle();
    assert.equal(page.elements.get('chat-status').textContent, '已验收');
    await btn('打开文件夹').click();
    assert.ok(page.elements.get('action-feedback').textContent.includes('out/example'));
    await btn('恢复到新目录').click();
    assert.ok(page.elements.get('action-feedback').textContent.includes('out/restored'));
    assert.match(page.elements.get('action-feedback').textContent, /按导出规则排除 2 个文件/);
    assert.equal(btn('恢复到新目录').disabled, false);
  });
  await scenario('amend_pause_resume', async () => {
    const page = mountDashboard(true, { clarifyFirst: true });
    await page.settle();
    await send(page, '测试');
    await complete(page, 2500);
    await send(page, '请测试 CSV 导出。');
    await complete(page, 2500);
    assert.equal(page.elements.get('pause-task').disabled, false);
    await page.elements.get('amend-task').click();
    assert.equal(page.elements.get('task-text').value, '补充：');
    await page.elements.get('pause-task').click();
    await page.settle();
    assert.equal(page.posts.at(-1).url, '/api/tasks/task-1/pause');
    assert.equal(page.elements.get('resume-task').disabled, false);
    await page.elements.get('resume-task').click();
    await page.settle();
    assert.equal(page.posts.at(-1).url, '/api/tasks/task-1/resume');
    assert.equal(page.elements.get('chat-status').textContent, '排队中');
  });

  // 9. Authentication gating and removed legacy controls.
  await scenario('authentication', async () => {
    const locked = mountDashboard(false);
    await locked.settle();
    locked.elements.get('task-text').value = 'disabled without local access or session';
    await locked.elements.get('task-text').fire('input');
    assert.equal(locked.elements.get('submit-task').disabled, true);
    locked.elements.get('new-task-form').fire('submit');
    await locked.settle();
    assert.equal(locked.posts.length, 0);
    const requests = [];
    const settings = mountDashboard(true, {requests});
    await settings.settle();
    const el = id => settings.elements.get(id);
    const panel = el('logs-panel');
    await el('nav-logs').click();
    assert.equal(panel.open, true);
    assert.ok(contains(el('logs-notes'), '模型调用暂停'));
    assert.equal(el('logs-tabs').children.length, 7);
    await el('logs-tabs').children.find(b => b.textContent === '路由追踪').click();
    assert.match(requests.at(-1), /category=route/);
    const trace = el('logs-list').children[0];
    assert.ok(contains(trace, '进度查询 → 已回答'));
    assert.ok(contains(trace, '权限检查 → 交互指令'));
    assert.ok(contains(trace, '初判为进度查询'));
    await trace.querySelector('.btn').click();
    assert.match(requests.at(-1), /trace_id=a{32}/);
    await el('logs-scope').querySelector('.btn').click();
    assert.match(requests.at(-1), /category=route/);
    await el('logs-next').click();
    assert.match(requests.at(-1), /cursor=older/);
    assert.ok(el('logs-next').disabled);
    await el('logs-prev').click();
    assert.doesNotMatch(requests.at(-1), /cursor=/);
    el('logs-problems').checked = true;
    el('logs-days').value = '1';
    el('logs-project').value = 'proj-a';
    el('logs-task').value = 'b'.repeat(32);
    await el('logs-filters').fire('submit');
    const filters = new URLSearchParams(requests.at(-1).split('?')[1]);
    assert.equal(filters.get('task_id'), 'b'.repeat(32));
    assert.equal(filters.get('project_id'), 'proj-a');
    assert.equal(filters.get('days'), '1');
    assert.equal(filters.get('problems'), '1');
    assert.ok(!el('logs-type').hidden);
    el('logs-type').value = 'failed';
    await el('logs-type').fire('change');
    assert.match(requests.at(-1), /status=failed/);
    await el('logs-reset').click();
    assert.ok(el('logs-type').hidden);
    assert.doesNotMatch(requests.at(-1), /task_id|project_id|problems/);
    await el('logs-close').click();
    assert.equal(el('logs-list').children.length, 0);
    assert.equal(panel.open, false);
    for (const id of ['system-panel', 'auth-panel', 'executor-mode', 'save-token', 'clear-token', 'actor']) {
      assert.equal(settings.elements.has(id), false);
    }
    assert.doesNotMatch(html, /会话认证|系统状态与设置|粘贴 Local API Token/);
    assert.doesNotMatch(script, /innerHTML|localStorage|sessionStorage/);
    assert.ok(!html.includes('发送中…'), 'no blocking "sending" button label remains');
    assert.ok(!html.includes('正在发送，等待受理'), 'no waiting-for-admission copy remains');
    assert.ok(!html.includes('仍在等待处理结果'), 'no long-running blocking copy remains');
  });

  // 10. Sidebar deletion of a clarification-only thread.
  await scenario('delete_clarification', async () => {
    const page = mountDashboard(true, { clarifyFirst: true });
    await page.settle();
    await send(page, '删除测试');
    await complete(page, 2500);
    const list = page.elements.get('task-list');
    const deleteButton = list.querySelector('.conv-delete');
    assert.ok(deleteButton, 'clarification thread is listed');
    page.confirm(false);
    await deleteButton.click();
    assert.equal(page.posts.at(-1).url, '/api/events');
    page.confirm(true);
    await list.querySelector('.conv-delete').click();
    await page.settle();
    assert.equal(page.posts.at(-1).url, '/api/sidebar/delete');
    assert.equal(page.posts.at(-1).payload.kind, 'thread');
    assert.equal(list.children.length, 0);
    assert.equal(page.elements.get('chat-title').textContent, '新对话');
  });

  // 11. Stage E T26: project selection + per-project receipt isolation.
  await scenario('project_receipts', async () => {
    const projects = [
      { id: 'proj-a', display_name: '项目 A', status: 'active' },
      { id: 'proj-b', display_name: '项目 B', status: 'active' },
    ];
    const page = mountDashboard(true, { projects, holdReceipts: true });
    await page.settle();
    const select = page.elements.get('project-select');
    assert.equal(page.elements.get('project-bar').hidden, false, 'project selector is shown in isolated mode');

    // Select project A and send a message; payload must carry project_id.
    select.value = 'proj-a';
    await select.fire('change');
    await send(page, 'A 项目的需求');
    assert.equal(page.posts[0].payload.project_id, 'proj-a', 'submitted payload is scoped to selected project');

    // Switch to project B while A's receipt is still pending.
    select.value = 'proj-b';
    await select.fire('change');
    await page.settle();
    assert.equal(page.elements.get('chat-title').textContent, '新对话', 'switching project starts a fresh unbound conversation');

    // Release A's receipt; it must not leak into project B's view.
    page.release();
    await complete(page, 4000);
    assert.ok(!contains(page.elements.get('detail-body'), 'A 项目的需求'), "project A's result never renders in project B");
    assert.equal(page.elements.get('submit-feedback').textContent, '');
    assert.equal(page.elements.get('chat-title').textContent, '新对话', 'project B conversation stays clean');
  });

  // 12. Stage E T29: switching back to project A still finds its own receipt.
  await scenario('switch_project', async () => {
    const projects = [{ id: 'proj-a', display_name: '项目 A', status: 'active' }];
    const page = mountDashboard(true, { projects });
    await page.settle();
    const select = page.elements.get('project-select');
    select.value = 'proj-a';
    await select.fire('change');
    await send(page, '在 A 中完成需求');
    await complete(page, 4000);
    assert.equal(page.elements.get('chat-title').textContent, '在 A 中完成需求');
    const lastPost = page.posts[0];
    assert.equal(lastPost.payload.project_id, 'proj-a');
  });

  await scenario('return_to_processing_chat', async () => {
    const projects = ['a','b'].map(id => ({id, display_name:id, status:'active'}));
    const page = mountDashboard(true, {projects, holdReceipts:true, clarifyFirst:true});
    const get = id => page.elements.get(id), list = get('task-list');
    async function pick(id) {
      get('project-select').value = id;
      await get('project-select').fire('change');
      await page.settle();
    }
    await page.settle();
    await pick('a');
    await send(page, '导出报表');
    const original = page.posts[0].payload.thread_key;
    get('task-text').value = '按月导出';
    await pick('b');
    await pick('a');
    assert.equal(get('chat-title').textContent, '导出报表');
    assert.equal(get('task-text').value, '按月导出');
    assert.equal(list.children.length, 1);
    assert.ok(contains(list, '处理中'));
    assert.ok(list.querySelector('.conv-delete').disabled);
    await send(page, get('task-text').value);
    assert.equal(page.posts[1].payload.kind, 'comment');
    assert.equal(page.posts[1].payload.thread_key, original);
    assert.equal(get('chat-title').textContent, '导出报表');
    assert.equal(list.children.length, 1);
    await pick('b');
    await list.querySelector('.conv-item').click();
    assert.equal(get('project-select').value, 'a');
    assert.ok(contains(get('detail-body'), '按月导出'));
    page.release();
    await complete(page);
    assert.equal(list.children.length, 1);
    assert.equal(get('chat-title').textContent, '导出报表');
    assert.equal(get('chat-status').textContent, '排队中');
    await pick('b');
    await pick('a');
    await send(page, '执行时保留标题');
    assert.equal(page.posts[2].payload.thread_key, original);
  });

  await scenario('background_clarification_and_new_chat', async () => {
    const projects = ['a','b'].map(id => ({id, display_name:id, status:'active'}));
    const page = mountDashboard(true, {projects, holdReceipts:true, clarifyFirst:true});
    const get = id => page.elements.get(id);
    await page.settle();
    const [a,b] = get('project-list').querySelectorAll('.project-link');
    await a.click();
    await send(page, '导出报表');
    get('task-text').value = '未发出的补充';
    await b.click();
    page.release();
    await complete(page);
    assert.equal(get('chat-title').textContent, '新对话');
    await a.click();
    await page.settle();
    assert.equal(get('chat-status').textContent, '待补充');
    assert.equal(get('task-text').value, '未发出的补充');
    await b.click();
    await a.click();
    await page.settle();
    await send(page, '按月导出');
    assert.equal(page.posts[1].payload.thread_key, page.posts[0].payload.thread_key);
    assert.equal(page.posts[1].payload.kind, 'comment');
    await complete(page);
    assert.equal(get('task-list').children.length, 1);
    await get('new-chat-btn').click();
    await send(page, '导出报表');
    assert.equal(page.posts[2].payload.kind, 'issue');
    assert.notEqual(page.posts[2].payload.thread_key, page.posts[0].payload.thread_key);
    await complete(page);
    assert.equal(get('task-list').children.length, 2);
  });

  await scenario('guide_is_optional_and_never_sends', async () => {
    const requests = [], history = {state:{},replaceState(state) {this.state=state;}};
    const page = mountDashboard(true,{history,requests,projects:[],dependencies:{healthy:false,
      dependencies:[{name:'docker',healthy:false,required:true},{name:'postgresql',healthy:false,required:false}]}});
    const get = id => page.elements.get(id);
    await page.settle();
    assert.equal(get('quick-start').hidden,false);
    assert.equal(get('profile-name').textContent,'共享控制台');
    assert.equal(requests.includes('/api/dependencies'),false);
    await get('start-open').click();
    assert.equal(get('start-guide').open,true);
    await get('guide-check').click();
    assert.match(get('guide-health').textContent,/Docker/);
    assert.doesNotMatch(get('guide-health').textContent,/PostgreSQL/);
    await get('settings-close').click();
    await get('start-simulate').click();
    assert.match(get('task-text').value,/模拟任务/);
    assert.equal(page.posts.length,0);
    assert.equal(history.state.guideDismissed,true);
    const other = mountDashboard(true,{history});
    await other.settle();
    assert.equal(other.elements.get('quick-start').hidden,true);
    const guest = mountDashboard(false,{});
    await guest.settle();
    assert.equal(guest.elements.get('start-guide').hidden,true);
    assert.equal(guest.elements.get('quick-start').hidden,true);
  });
  await scenario('history_project_groups_and_identity', async () => {
    const projects = ['甲','乙'].map((name,i) => ({id:'p'+i,display_name:name+'项目',status:'active'}));
    const page = mountDashboard(true,{projects,viewer:'viewer',actors:['viewer','owner'],holdReceipts:true,
      initialTasks:projects.map((p,i) => ({id:'t'+i,thread_id:'th'+i,actor:'owner',project_id:p.id,status:'accepted',title:'相同标题'})),
      initialThreads:[{id:'th1',actor:'owner',external_key:'web:th1',status:'active',has_tasks:true},
        {id:'q',actor:'owner',title:'询问',status:'answered',project_id:'p0',has_tasks:false}]});
    const get = id => page.elements.get(id), list = get('task-list');
    await page.settle();
    assert.equal(get('quick-start').hidden,true);
    assert.equal(list.children.length,3);
    assert.ok(contains(list,'甲项目'));
    await get('history-group').click();
    assert.equal(list.children.length,2);
    assert.equal(list.querySelectorAll('.conv-item').length,3);
    get('search').value='乙项目';
    await get('search').fire('input');
    assert.equal(list.querySelectorAll('.conv-item').length,1);
    assert.equal(get('project-select').value,'');
    await list.querySelector('.conv-item').click();
    assert.equal(get('project-select').value,'p1');
    assert.equal(get('actor-label').textContent,'viewer');
    assert.equal(get('task-actor').textContent,'owner');
    get('search').value='';
    await get('history-current').click();
    assert.equal(list.children.length,1);
    await get('history-all').click();
    assert.equal(list.children.length,3);
    await send(page,'本次继续');
    assert.equal(page.posts.at(-1).payload.actor,'owner');
  });

  // Drafts stay attached to the current project and conversation until sent.
  await scenario('project_drafts', async () => {
    const page = mountDashboard(true, { projects: [
      { id:'proj-a', display_name:'项目 A', status:'active' },
      { id:'proj-b', display_name:'项目 B', status:'active' }
    ], initialTasks:[{id:'task-a', title:'来自 A', thread_id:'thread-a', project_id:'proj-a', status:'answered'}],
    initialThreads:[{id:'thread-a', title:'来自 A', external_key:'existing-a', status:'active', has_tasks:true}] });
    await page.settle();
    const field = page.elements.get('task-text');
    const selector = page.elements.get('project-select');
    selector.value = 'proj-b';
    await selector.fire('change');
    field.value = 'B 项目的草稿';
    await page.elements.get('task-list').querySelector('.conv-item').click();
    assert.equal(selector.value, 'proj-a');
    assert.equal(field.value, '');
    field.value = 'A 会话的草稿';
    await page.elements.get('new-chat-btn').click();
    assert.equal(field.value, '');
    selector.value = 'proj-b';
    await selector.fire('change');
    assert.equal(field.value, 'B 项目的草稿');
    await page.elements.get('task-list').querySelector('.conv-item').click();
    assert.equal(field.value, 'A 会话的草稿');
    await send(page, field.value);
    assert.equal(page.posts[0].payload.project_id, 'proj-a');
    assert.equal(page.posts[0].payload.thread_key, 'existing-a');
  });
  // Thread-only clarifications omit the project in the sidebar response.
  await scenario('thread_project', async () => {
    const page = mountDashboard(true, { clarifyFirst:true, projects:[
      {id:'proj-a', display_name:'项目 A', status:'active'},
      {id:'proj-b', display_name:'项目 B', status:'active'}
    ] });
    await page.settle();
    const select = page.elements.get('project-select');
    const field = page.elements.get('task-text');
    select.value = 'proj-a';
    await select.fire('change');
    await send(page, '需要测试');
    await complete(page);
    assert.equal(page.elements.get('chat-status').textContent, '待补充');
    field.value = '测试项目 A 的导出';
    select.value = 'proj-b';
    await select.fire('change');
    assert.equal(field.value, '');
    await page.elements.get('task-list').querySelector('.conv-item').click();
    assert.equal(select.value, 'proj-a');
    assert.equal(field.value, '测试项目 A 的导出');
    await send(page, field.value);
    assert.equal(page.posts.at(-1).payload.project_id, 'proj-a');
    assert.equal(page.posts.at(-1).payload.thread_key, page.posts[0].payload.thread_key);
  });
  // Native selection, cancellation, and web fallback.
  await scenario('folder_picker', async () => {
    const picker = { path: '' };
    const page = mountDashboard(true, { picker });
    await page.settle();
    await page.elements.get('project-local').click();
    assert.equal(page.elements.get('local-project').open, false);
    picker.path = 'D:/本地 项目';
    await page.elements.get('project-local').click();
    assert.equal(page.elements.get('local-project-path').value, picker.path);
    assert.equal(page.elements.get('local-project-list').style.display, 'none');
    assert.equal(page.posts.length, 0);
    await page.elements.get('local-project-submit').click();
    assert.equal(page.posts[0].payload.root_ref, picker.path);
    assert.equal(page.posts[0].payload.initialize_git, undefined);
  });
  await scenario('project_registration', async () => {
    const projects = [{ id: 'proj-a', display_name: '项目 A', status: 'active' }];
    const page = mountDashboard(true, { projects });
    await page.settle();
    await page.elements.get('project-local').click();
    await page.settle();
    const dialog = page.elements.get('local-project');
    assert.equal(dialog.open, true, 'local directory dialog opens');
    assert.equal(page.elements.get('local-project-path').value, '/home/tester');
    const entries = page.elements.get('local-project-list').querySelectorAll('.local-project-item');
    const repoEntry = entries.find(item => item.textContent.includes('repo-local'));
    assert.ok(repoEntry, 'subdirectory entry is listed');
    await repoEntry.click();
    await page.settle();
    assert.equal(page.elements.get('local-project-path').value, '/home/tester/repo-local');
    page.elements.get('local-project-name').value = '本地仓库';
    await page.elements.get('local-project-submit').click();
    await page.settle();
    const registerPost = page.posts.find(p => p.url.startsWith('/api/projects/register'));
    assert.ok(registerPost, 'register request sent');
    assert.equal(registerPost.payload.root_ref, '/home/tester/repo-local');
    assert.equal(registerPost.payload.display_name, '本地仓库');
    assert.equal(registerPost.payload.repository, 'example/demo');
    assert.equal(dialog.open, false, 'dialog closes after creation');
    assert.match(page.elements.get('project-feedback').textContent, /已打开本地工作区/);
    assert.equal(page.elements.get('project-select').value, 'proj-local');
  });

  await scenario('snapshot ownership errors explain the stop and retain the original log', async () => {
    for (const [field, reason] of [['base_commit', '快照与本轮确认的代码版本不一致'], ['ticket_id', '快照属于另一项任务']]) {
      const error = 'UserError: workspace snapshot ownership mismatch (' + field + ') for snap-example';
      const page = mountDashboard(true, { initialTasks: [
        {id:'failed-snapshot', title:'修改导出', status:'failed', attempt:1, error}
      ] });
      await page.settle();
      await page.elements.get('task-list').querySelector('.conv-item').click();
      const body = page.elements.get('detail-body');
      assert.ok(contains(body, reason + '。系统已停止恢复，避免覆盖当前文件。请核对项目和任务轮次，确认后再重试。'));
      assert.ok(contains(body.querySelector('.exec-details'), error));
    }
    const error = 'RuntimeError: context_resume_blocked[takeover_disabled]';
    const page = mountDashboard(true, { initialTasks: [
      {id:'failed-context', title:'原任务', status:'failed', attempt:2, error}
    ] });
    await page.settle();
    await page.elements.get('task-list').querySelector('.conv-item').click();
    const body = page.elements.get('detail-body');
    assert.match(body.querySelector('.err').textContent, /按原需求重新开始/);
    assert.ok(contains(body.querySelector('.exec-details'), error));
  });

  // Navigation uses the latest round, and shortcuts only add editable text.
  await scenario('navigation', async () => {
    const page = mountDashboard(true, { initialTasks: [
      {id:'old', thread_id:'one', status:'ready_for_review', created_at:'2026-01-01'},
      {id:'new', thread_id:'one', title:'修复导出', status:'running', created_at:'2026-01-02'},
      {id:'second', title:'验收', status:'ready_for_review'},
      {id:'third', title:'确认', status:'awaiting_clarification'},
      {id:'fourth', title:'暂停', status:'paused'}
    ] });
    await page.settle();
    const get = id => page.elements.get(id);
    assert.equal(get('workbench').className, 'chat-main welcome');
    assert.equal(get('mode-label').textContent, '模拟执行');
    for (const name of ['pause','resume','cancel','retry']) assert.equal(get(name + '-task').hidden, true);
    assert.equal(get('waiting-count').textContent, '2');
    await get('nav-waiting').click();
    assert.equal(get('task-list').children.length, 2);
    assert.equal(contains(get('task-list'), '修复导出'), false);
    await get('nav-active').click();
    assert.equal(get('task-list').children.length, 2);
    get('search').value = '导出';
    await get('search').fire('input');
    assert.equal(get('task-list').children.length, 1);
    await get('task-list').querySelector('.conv-item').click();
    assert.equal(get('workbench').className, 'chat-main');
    assert.equal(get('pause-task').hidden, false);
    assert.equal(get('retry-task').hidden, true);
    await get('toggle-sidebar').click();
    await get('nav-chats').click();
    assert.equal(get('sidebar').className, 'sidebar');
    assert.equal(get('task-list').children.length, 4);
    assert.equal(get('chat-title').textContent, '修复导出');
    await get('new-chat-btn').click();
    get('task-text').value = '草稿';
    await get('example').click();
    assert.match(get('task-text').value, /^草稿\n模拟任务/);
    assert.equal(page.posts.length, 0);
    assert.equal(get('submit-task').disabled, false);
    await get('appearance').click();
    assert.equal(get('theme').value, 'dark');
    await get('appearance').click();
    assert.equal(get('theme').value, 'light');
  });
  await scenario('wallpaper_without_browser_storage', async () => {
    const page = mountDashboard(true);
    await page.settle();
    const get = id => page.elements.get(id);
    await get('nav-settings').click();
    get('settings-search').value = '背景图片';
    await get('settings-search').fire('input');
    assert.equal(get('tab-appearance').hidden, false);
    assert.equal(get('tab-general').hidden, true);
    await get('tab-appearance').click();
    assert.match(get('wallpaper-status').textContent, /无法读取本地背景/);
    const input = get('wallpaper-file');
    for (const [type, size, hint] of [['image/svg+xml', 200, /JPG/], ['image/png', 10485761, /10 MB/]]) {
      input.files = [{type, size}];
      await input.fire('change');
      assert.match(get('wallpaper-status').textContent, hint);
      assert.equal(input.value, '');
    }
    assert.equal(page.document.documentElement['data-wallpaper'], undefined);
    assert.equal(page.posts.length, 0);
  });
  await scenario('mobile_sidebar', async () => {
    const page = mountDashboard(true, { width:390, projects:[] });
    await page.settle();
    const get = id => page.elements.get(id);
    assert.equal(get('open-sidebar').hidden, false);
    await get('open-sidebar').click();
    assert.equal(get('workbench').inert, true);
    await get('scrim').click();
    assert.equal(get('workbench').inert, false);
    await send(page, '已存在的对话');
    await complete(page);
    await get('project-new').click();
    assert.match(page.posts.at(-1).url, /repository=example%2Fdemo/);
    assert.equal(get('chat-title').textContent, '新对话');
    await send(page, '新项目需求');
    const latest = page.posts.at(-1).payload;
    assert.equal(latest.project_id, 'proj-new');
    assert.equal(latest.kind, 'issue');
    assert.notEqual(latest.thread_key, page.posts[0].payload.thread_key);
  });
  await scenario('token_usage', async () => {
    const page = mountDashboard(true, {
      initialTasks: [
        {id:'t1', title:'第一轮', status:'running', thread_id:'common',
         token_usage:{total_tokens:12050, prompt_tokens:12000, completion_tokens:50, unconfirmed_requests:1,
                      execution_tokens:11900, auxiliary_tokens:150, unallocated_requests:2, disputed_requests:1}},
        {id:'t2', title:'第二轮', status:'blocked', thread_id:'common',
         token_usage:{total_tokens:808, prompt_tokens:null, completion_tokens:null, unconfirmed_requests:0}},
        {id:'t3', title:'模拟任务', status:'accepted'}
      ],
      initialThreads:[{id:'q', title:'普通答复', status:'answered', has_tasks:false}]
    });
    await page.settle();
    const get = id => page.elements.get(id);
    await get('nav-settings').click();
    assert.equal(get('settings').open, true);
    assert.equal(get('token-unlimited')['aria-pressed'], 'true');
    assert.equal(get('token-limit').disabled, true);
    const rows = get('token-history').children;
    assert.equal(rows.length, 3, 'show each task separately and exclude thread-only answers');
    const first = rows.find(r => r.value === 't1');
    assert.ok(contains(first, '12,050 Token'));
    assert.ok(contains(first, '输入 12,000 · 输出 50'));
    assert.ok(contains(first, '1 次请求未确认'));
    assert.ok(contains(first, '执行 11,900 Token'));
    assert.ok(contains(first, '辅助 150 Token'));
    assert.ok(contains(first, '2 次批量请求未分摊'));
    assert.ok(contains(first, '1 笔用量有冲突'));
    assert.ok(contains(get('token-history'), '历史记录仅有合计'));
    assert.ok(contains(get('token-history'), '暂无记录'));
    await get('token-limited').click();
    for (const input of ['0', '1.5', '1e6', '-8', '', '9007199254740992']) {
      get('token-limit').value = input;
      await get('token-form').requestSubmit();
      assert.equal(page.posts.length, 0);
    }
    get('token-limit').value = '34000';
    await get('token-form').requestSubmit();
    assert.deepEqual(page.posts.at(-1).payload, {executor_task_tokens:34000});
    await get('settings-close').click();
    await get('nav-settings').click();
    assert.equal(get('token-limit').value, '34000');
    await get('token-unlimited').click();
    await get('token-form').requestSubmit();
    assert.deepEqual(page.posts.at(-1).payload, {executor_task_tokens:0});
    await first.click();
    assert.equal(get('settings').open, false);
    assert.ok(contains(get('detail-body'), '12,050 Token · 输入 12,000 · 输出 50 · 1 次请求未确认'));
  });
  await scenario('project_delete', async () => {
    const options = {busy:true, projects:[
      {id:'mine',binding_version:3,display_name:'Atlas',status:'active',can_delete:true},
      {id:'shared',binding_version:1,display_name:'Shared',status:'active',can_delete:false}
    ]};
    const page = mountDashboard(true, options);
    await page.settle();
    const get = id => page.elements.get(id);
    const list = get('project-list');
    assert.equal(list.querySelectorAll('.project-more').length,1);
    await list.querySelector('.project-link').click();
    await list.querySelector('.project-more').click();
    await get('project-delete').click();
    assert.match(get('delete-project-heading').textContent,/Atlas/);
    await get('delete-project-cancel').click();
    assert.equal(page.posts.length,0);
    await list.querySelector('.project-more').click();
    await get('project-delete').click();
    await get('delete-project-confirm').click();
    assert.equal(get('delete-project-dialog').open,true);
    assert.match(get('delete-project-error').textContent,/项目仍有任务/);
    assert.equal(get('project-select').value,'mine');
    options.busy = false;
    await get('delete-project-confirm').click();
    assert.deepEqual(page.posts.at(-1).payload,{id:'mine',binding_version:3});
    assert.equal(get('delete-project-dialog').open,false);
    assert.equal(get('project-select').value,'');
    assert.equal(list.children.length,1);
    assert.equal(list.children[0].textContent,'Shared');
  });

  await scenario('workspace_and_feature_settings', async () => {
    const page = mountDashboard(true, {projects:[{id:'atlas',display_name:'Atlas',status:'active'}]});
    await page.settle();
    const get = id => page.elements.get(id);
    await get('project-list').children[0].click();
    assert.equal(get('project-select').value,'atlas');
    await get('nav-settings').click();
    assert.equal(get('general-pane').hidden,false);
    await get('tab-advanced').click();
    assert.equal(get('advanced-pane').hidden,false);
    await page.settle();
    assert.equal(get('admin-input'),undefined);
    assert.equal(get('config-editor').hidden,false);
    const rows = () => get('config-results').querySelectorAll('.config-row');
    assert.equal(rows().length,2);
    const workers = rows()[0].querySelector('.field-controls').children[0];
    workers.value = '2.5';
    await workers.fire('input');
    assert.equal(get('config-review').disabled,true);
    workers.value = '4';
    await workers.fire('input');
    get('config-find').value = '读取';
    await get('config-find').fire('input');
    assert.equal(rows().length,1);
    assert.equal(get('config-review').disabled,false);
    await get('config-review').click();
    assert.equal(get('confirm-changes').open,true);
    await get('config-save').click();
    assert.deepEqual(page.posts.at(-1).payload,{revision:'one',changes:{workers:4}});
    await get('settings-close').click();
    assert.equal(rows().length,0);
    assert.equal(get('config-editor').hidden,true);
  });
  await scenario('governed_settings', async () => {
    const page = mountDashboard(true, {governed:true});
    await page.settle();
    const get = id => page.elements.get(id);
    await get('nav-settings').click();
    assert.match(get('token-feedback').textContent, /双人审批/);
    for (const id of ['token-apply','token-unlimited','token-limited','token-limit']) {
      assert.equal(get(id).disabled, true);
    }
    await get('token-form').requestSubmit();
    assert.equal(page.posts.length, 0);
  });
  await scenario('legacy_settings', async () => {
    const page = mountDashboard(true, {oldServer:true});
    await page.settle();
    const get = id => page.elements.get(id);
    await get('nav-settings').click();
    assert.match(get('token-feedback').textContent, /重启服务/);
    assert.equal(get('token-apply').disabled, true);
    await get('token-form').requestSubmit();
    assert.equal(page.posts.length, 0);
  });
  for (const authed of [true, false]) await scenario('token_save_' + (authed ? 'error' : 'locked'), async () => {
    const page = mountDashboard(authed, {saveError:true});
    await page.settle();
    const get = id => page.elements.get(id);
    await get('nav-settings').click();
    assert.equal(get('token-apply').disabled, !authed);
    await get('token-form').requestSubmit();
    assert.equal(page.posts.length, authed ? 1 : 0);
    assert.equal(get('token-feedback').className, 'invalid');
  });
  await scenario('model_provider_templates', async () => {
    const calls = [];
    const page = mountDashboard(true, {models:true, width:390, onLibrary:data => calls.push(data)});
    const get = id => page.elements.get(id);
    const kind = get('profile-kind');
    const choose = async value => { kind.value = value; await kind.fire('change'); };
    await page.settle();
    await get('nav-settings').click();
    await get('tab-models').click();
    await get('library-add').click();
    assert.equal(kind.value, 'api');
    assert.equal(get('profile-url').value, '');
    const templates = kind.children.flatMap(group => group.children.map(option => option.value));
    const urls = new Set();
    for (const id of templates.filter(id => !['codex','ollama','lmstudio'].includes(id))) {
      await choose(id);
      const url = get('profile-url').value;
      assert.match(url, /^https:\/\/[a-z0-9.-]+(?:\/[a-z0-9._-]+)*$/);
      assert.doesNotMatch(url, /\/chat\/completions$/);
      assert.match(get('profile-model').value, /^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,119}$/);
      assert.match(get('profile-docs').href, /^https:\/\//);
      assert.equal(get('profile-docs').hidden, false);
      assert.equal(get('profile-key').value, '');
      urls.add(url);
    }
    assert.equal(urls.size, 20);
    assert.equal(calls.length, 0);
    await choose('qwen');
    assert.equal(get('profile-url').value, 'https://dashscope.aliyuncs.com/compatible-mode/v1');
    assert.equal(get('profile-model').value, 'qwen-plus');
    get('profile-key').value = 'temporary';
    get('profile-window').value = '8192';
    await get('profile-discover').click();
    assert.equal(get('profile-select').hidden, false);
    await choose('qwen-intl');
    assert.equal(get('profile-url').value, 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1');
    assert.equal(get('profile-key').value, '');
    assert.equal(get('profile-window').value, '');
    assert.equal(get('profile-select').hidden, true);
    assert.equal(get('profile-options').children.length, 0);
    await choose('openai');
    get('profile-model').value = 'another-chat-model';
    get('profile-key').value = 'temporary';
    await get('profile-editor').requestSubmit();
    assert.deepEqual(calls.at(-1).profile, {id:'', name:'', kind:'api', base_url:'https://api.openai.com/v1',
      key:'temporary', clear_key:false, model:'another-chat-model', window:0, enabled:true});
    const row = get('library-list').children.at(-1);
    assert.match(row.children[1].children[1].textContent, /OpenAI/);
    await row.children[2].click();
    assert.equal(kind.value, 'openai');
    assert.equal(get('profile-model').value, 'another-chat-model');
    assert.equal(get('profile-key').value, '');
    assert.match(get('profile-key').placeholder, /已保存/);
    get('profile-key').value = 'temporary';
    get('profile-url').value = 'https://api.openai.com.example.invalid/v1';
    await get('profile-url').fire('input');
    assert.equal(kind.value, 'api');
    assert.equal(get('profile-docs').hidden, true);
    assert.equal(get('profile-model').value, 'another-chat-model');
    assert.equal(get('profile-key').value, '');
    assert.match(get('profile-key').placeholder, /重新填写/);
    await choose('gemini');
    assert.equal(get('profile-url').value, 'https://generativelanguage.googleapis.com/v1beta/openai');
    await choose('codex');
    assert.equal(get('profile-url-field').hidden, true);
    assert.equal(get('profile-key-field').hidden, true);
    assert.equal(get('profile-model').value, '');
    await choose('lmstudio');
    assert.equal(get('profile-url').value, 'http://127.0.0.1:1234/v1');
    assert.equal(get('profile-url-field').hidden, false);
    await choose('api');
    assert.equal(get('profile-url').value, '');
  });
  await scenario('custom_model_library', async () => {
    const page = mountDashboard(true, {models:true, holdReceipts:true});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('nav-settings').click();
    await get('tab-models').click();
    await get('library-add').click();
    get('profile-kind').value = 'ollama';
    await get('profile-kind').fire('change');
    assert.equal(get('profile-url').value, 'http://127.0.0.1:11434/v1');
    await get('profile-discover').click();
    get('profile-select').value = get('profile-select').children[1].value;
    await get('profile-select').fire('change');
    assert.equal(get('profile-model').value, 'demo-local:1');
    get('profile-alias').value = 'Local model';
    get('profile-key').value = 'temporary';
    await get('profile-verify').click();
    assert.match(get('profile-message').textContent, /连接成功/);
    await get('profile-editor').requestSubmit();
    assert.equal(get('profile-key').value, '');
    const id = 'custom-' + '1'.repeat(32);
    assert.equal(get('task-provider').children.at(-1).value, id);
    const [worker] = get('model-rows').querySelectorAll('.model-row');
    worker.children[1].value = id;
    await worker.children[1].fire('change');
    assert.equal(worker.children[2].value, 'demo-local:1');
    assert.equal(worker.children[2].disabled, true);
    await get('model-form').requestSubmit();
    assert.equal(page.posts.at(-1).payload.roles.executor.provider, id);
    await get('settings-close').click();
    await send(page, '用本地模型执行');
    assert.equal(page.posts.at(-1).payload.executor_provider, id);
    assert.doesNotMatch(JSON.stringify(page.posts), /temporary|11434/);
  });
  await scenario('cli_role_selector_and_vendor_setup',async () => {
    const calls = [];
    const modelData = {
      codex_models:Array.from({length:9},(_,i) => 'demo-'+i),
      cli_adapters:['codex','agy','claude','copilot','gemini','qwen','kimi','acp'].map(id => ({
        id, name:id === 'agy' ? 'Google · Antigravity CLI（反重力）' : id, login:id, command:id, docs:'https://example.invalid',
        installed:['codex','agy'].includes(id), efforts:['low','high'],discovery:true
      }))
    };
    const page = mountDashboard(true,{models:true,grouped:true,modelData,onLibrary:x=>calls.push(x)});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('nav-settings').click();
    await get('tab-models').click();
    const [planner, worker, verifier] = get('model-rows').children;
    worker.children[1].value = 'codex';
    await worker.children[1].fire('change');
    const field = worker.children[2];
    field.value = 'demo-3'; await field.fire('input');
    await field.click();
    assert.equal(get('model-query').value,'');
    assert.equal(get('model-options').children.length,9);
    get('model-query').value = 'demo-8';
    await get('model-query').fire('input');
    assert.equal(get('model-options').children.length,1);
    assert.equal(field.value,'demo-3');
    await get('model-options').children[0].click();
    assert.equal(field.value,'demo-8');
    assert.equal(verifier.children[2].value,'');
    await field.click();
    assert.equal(get('model-options').children.length,9);
    await get('model-refresh').click();
    assert.equal(calls.at(-1).action,'refresh');
    assert.equal(field.value,'demo-8');
    get('model-menu').hidePopover();
    planner.children[1].value = 'add-cli';
    await planner.children[1].fire('change');
    assert.equal(get('cli-grid').children.length,8);
    get('cli-search').value = '反重力';
    await get('cli-search').fire('input');
    assert.equal(get('cli-grid').children.length,1);
    await get('cli-grid').children[0].click();
    assert.equal(get('profile-kind').value,'cli:agy');
    assert.equal(get('profile-key-field').hidden,true);
    await get('cli-inspect').click();
    assert.match(get('cli-detected').textContent,/需要登录/);
    await get('profile-discover').click();
    assert.equal(get('cli-checklist').children.length,2);
    for (const row of get('cli-checklist').children) {
      row.children[0].checked = true; await row.children[0].fire('change');
    }
    get('cli-effort').value = 'high';
    await get('profile-editor').requestSubmit();
    const saved = calls.at(-1).profile;
    assert.deepEqual([saved.kind,saved.adapter_id,saved.model,saved.effort],['cli','agy','first','high']);
    assert.deepEqual(saved.additional_models,['second']);
    assert.equal(saved.key,'');
    assert.equal(get('model-rows').children[0].children[1].value,'custom-' + '1'.repeat(32));
    assert.equal(get('model-rows').children[1].children[2].value,'demo-8');
    await get('model-rows').children[0].children[2].click();
    assert.equal(get('model-options').children.length,2);
    assert.equal(get('model-default').hidden,true);
    await get('model-options').children[0].click();
    await get('model-form').requestSubmit();
    assert.equal(page.posts.at(-1).payload.groups.core.worker.codex,'demo-8');
    assert.equal(page.posts.at(-1).payload.groups.special.planner.provider,'custom-' + '1'.repeat(32));
  });
  await scenario('role_defaults_and_overrides', async () => {
    const page = mountDashboard(true, {models:true, grouped:true, width:390});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('nav-settings').click();
    await get('tab-models').click();
    const rows = get('model-rows');
    const [planner, worker, verifier, auxiliary, expert] = rows.children;
    assert.equal(rows.children.length, 5);
    const labels = items => items.map(row => row.children[0].textContent);
    assert.deepEqual(labels([planner, worker, verifier]), ['需求规划','任务执行','质量验收']);
    assert.equal(auxiliary.open || expert.open, false);
    const others = auxiliary.querySelectorAll('.model-row');
    assert.deepEqual(labels(others), ['对话助手','长期记忆','运行监控']);
    assert.equal(expert.querySelectorAll('.model-row').length, 0);
    const [router,, watchdog] = others;
    auxiliary.open = true;
    router.children[2].value = 'shared-router';
    await router.children[2].fire('input');
    assert.match(watchdog.children[2].placeholder, /shared-router/);
    worker.children[1].value = 'codex';
    await worker.children[1].fire('change');
    assert.match(planner.children[2].placeholder, /Codex/);
    expert.open = true;
    const picker = expert.querySelector('.model-rule-picker');
    const add = expert.querySelector('.model-rule-add').children[1];
    assert.equal(picker.options.length, 12);
    assert.equal(add.disabled, true);
    picker.value = 'summary';
    await picker.fire('change');
    assert.equal(add.disabled, false);
    await add.click();
    const summary = rows.querySelector('.model-rule');
    assert.equal(summary.children[2].value, 'shared-router');
    assert.equal(rows.querySelector('.model-rule-picker').options.some(o => o.value === 'summary'), false);
    summary.children[2].value = 'own-summary';
    await summary.children[2].fire('input');
    assert.equal(page.posts.length, 0);
    await get('model-form').requestSubmit();
    const {groups, revision} = page.posts.at(-1).payload;
    assert.equal(revision, 'a'.repeat(64));
    assert.equal(groups.overrides.summary.deepseek, 'own-summary');
    assert.equal(groups.special.planner.provider, 'inherit');
    assert.equal(groups.core.router.deepseek, 'shared-router');
    assert.equal(get('task-provider').value, 'codex');
    const again = rows.querySelector('.expert-models');
    assert.equal(again.open, true);
    assert.equal(rows.querySelector('.auxiliary-models').open, true);
    assert.equal(contains(again, '已单独指定 1 项'), true);
    await again.querySelector('.model-rule-remove').click();
    assert.equal(rows.querySelectorAll('.model-rule').length, 0);
    assert.equal(rows.querySelector('.model-rule-picker').options.length, 12);
    await get('model-form').requestSubmit();
    assert.equal(page.posts.at(-1).payload.revision, 'b'.repeat(64));
    assert.deepEqual(page.posts.at(-1).payload.groups.overrides, {});
    await get('settings-close').click();
    await get('composer-models').click();
    assert.equal(rows.querySelector('.auxiliary-models').open, false);
    assert.equal(rows.querySelector('.expert-models').open, false);
  });
  await scenario('preserve_existing_model_assignments', async () => {
    const id = 'custom-' + '2'.repeat(32);
    const spec = (provider, deepseek, codex = '') => ({provider, deepseek, codex});
    const groups = {
      core:{worker:spec('deepseek','main'), verifier:spec('codex','fallback','verify'),
        router:spec('deepseek','assistant'), memory:spec(id,'unused')},
      special:{planner:spec('inherit','kept','kept-cli'), watchdog:spec('codex','','monitor')},
      overrides:{executor:spec('codex','','pinned'), test_generator:spec(id,''), memory:spec('deepseek','archive')}
    };
    const page = mountDashboard(true, {models:true, grouped:true, modelData:{
      groups:structuredClone(groups), independent_planner:true, defaults:{planner:'planner-v2', executor:'worker-default'},
      profiles:[{id,kind:'api',name:'Profile',model:'profile-id',enabled:true}]
    }});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('composer-models').click();
    const rows = get('model-rows');
    const [planner, worker,,, expert] = rows.children;
    assert.match(planner.children[2].placeholder, /planner-v2/);
    assert.match(worker.children[3].textContent, /专家设置优先/);
    assert.equal(expert.open, false);
    assert.equal(expert.querySelectorAll('.model-rule').length, 3);
    assert.equal(expert.querySelectorAll('.model-rule')[1].children[2].value, 'profile-id');
    await get('model-form').requestSubmit();
    assert.deepEqual(page.posts.at(-1).payload.groups, groups);
    rows.querySelector('.expert-models').open = true;
    const picker = rows.querySelector('.model-rule-picker');
    picker.value = 'context_review';
    await picker.fire('change');
    await rows.querySelector('.model-rule-add').children[1].click();
    const context = rows.querySelectorAll('.model-rule').at(-1);
    assert.equal(context.children[2].value, 'pinned');
    context.children[2].value = 'compact';
    await context.children[2].fire('input');
    await rows.querySelectorAll('.model-rule')[2].querySelector('.model-rule-remove').click();
    await get('model-form').requestSubmit();
    delete groups.overrides.memory;
    groups.overrides.context_review = spec('codex','','compact');
    assert.deepEqual(page.posts.at(-1).payload.groups, groups);
  });
  await scenario('all_model_rules_and_failed_save', async () => {
    const page = mountDashboard(true, {models:true, grouped:true, saveError:true,
      modelData:{independent_planner:true}});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('composer-models').click();
    const rows = get('model-rows');
    rows.querySelector('.expert-models').open = true;
    for (let remaining = 11; remaining > 0; remaining--) {
      const picker = rows.querySelector('.model-rule-picker');
      assert.equal(picker.options.length, remaining + 1);
      picker.value = picker.options[1].value;
      await picker.fire('change');
      await rows.querySelector('.model-rule-add').children[1].click();
    }
    assert.equal(rows.querySelector('.model-rule-picker'), null);
    await get('model-form').requestSubmit();
    assert.match(get('model-feedback').textContent, /保存失败/);
    assert.equal(rows.querySelector('.expert-models').open, true);
    assert.equal(rows.querySelectorAll('.model-rule').length, 11);
    const {overrides} = page.posts.at(-1).payload.groups;
    assert.equal(Object.keys(overrides).length, 11);
    assert.deepEqual(overrides.planner, {provider:'deepseek', deepseek:'', codex:''});
    assert.equal(overrides.watchdog.provider, 'deepseek');
    await rows.querySelector('.model-rule-remove').click();
    assert.equal(rows.querySelector('.model-rule-picker').options.length, 2);
  });
  await scenario('drafts_and_request_choices_survive_rejection', async () => {
    const flows = {revision:'one', agents:[{id:'a',name:'分析',permission:'read',provider:'inherit',
      model:'',instructions:'分析'}], flows:[{id:'plan', name:'先确认', nodes:[{agent:'a'}],max_repairs:0}]};
    for (const options of [{refuseOnce:true},{rejectText:'恢复原选择'}]) {
      const page = mountDashboard(true,{models:true,flows,...options});
      const get = id => page.elements.get(id);
      await page.settle();
      for (const [id,value] of [['task-flow','plan'],['task-provider','codex']]) {
        get(id).value = value; await get(id).fire('change');
      }
      await send(page,'恢复原选择');
      await complete(page);
      assert.equal(get('task-text').value,'恢复原选择');
      assert.equal(get('task-provider').value,'codex');
      assert.equal(get('task-flow').value,'plan');
      assert.equal(page.beforeUnload(),true);
      await send(page,'改完再发');
      const request = page.posts.at(-1).payload;
      assert.equal(request.kind,'issue');
      assert.equal(request.executor_provider,'codex');
      assert.equal(request.agent_flow_id,'plan');
      assert.equal(get('task-flow').value,'');
      assert.equal(page.beforeUnload(),false);
    }
    const busy = mountDashboard(true,{models:true,flows,rejectText:'上一次'});
    const get = id => busy.elements.get(id);
    await busy.settle();
    get('task-provider').value = 'codex'; await get('task-provider').fire('change');
    await send(busy,'上一次');
    get('task-text').value='下一条'; await get('task-text').fire('input');
    await complete(busy);
    assert.equal(get('task-text').value,'下一条');
    assert.equal(get('retry-draft').hidden,false);
    busy.confirm(false); await get('retry-restore').click();
    assert.equal(get('task-text').value,'下一条');
    busy.confirm(true); await get('retry-restore').click();
    assert.equal(get('task-text').value,'上一次');
    assert.equal(get('task-provider').value,'codex');
  });
  await scenario('models_preserve_forms_and_warn_before_discard', async () => {
    const page = mountDashboard(true,{models:true,grouped:true});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('composer-models').click();
    assert.equal(page.beforeUnload(),false);
    const field = get('model-rows').querySelector('.model-row').children[1];
    field.value = 'codex'; await field.fire('change');
    page.confirm(false);
    assert.equal(page.beforeUnload(),true);
    await get('settings-close').click();
    assert.equal(get('settings').open,true);
    await get('library-add').click();
    get('profile-alias').value = '模型草稿';
    await get('tab-general').click();
    await get('tab-models').click();
    assert.equal(get('model-actions').hidden,true);
    assert.equal(get('profile-editor').hidden,false);
    assert.equal(get('profile-alias').value,'模型草稿');
    await get('profile-back').click();
    assert.equal(get('profile-editor').hidden,false);
    page.confirm(true); await get('profile-back').click();
    assert.equal(get('profile-editor').hidden,true);
    assert.equal(get('model-rows').querySelector('.model-row').children[1].value,'codex');
    await get('settings-close').click();
    assert.equal(page.beforeUnload(),false);
    await get('composer-models').click();
    await get('library-add').click();
    get('profile-key').value = 'temporary';
    assert.equal(page.beforeUnload(),true);
    page.confirm(false); await get('settings-close').click();
    assert.equal(get('settings').open,true);
    page.confirm(true); await get('settings-close').click();
    assert.equal(get('profile-key').value,'');
    assert.equal(page.beforeUnload(),false);
  });
  await scenario('revision_is_bound_without_exposing_editable_identifiers', async () => {
    const id = '1'.repeat(32);
    const page = mountDashboard(true,{refuseOnce:true,holdReceipts:true,initialThreads:[
      {id:'t',external_key:'web:t',status:'ready_for_review',has_tasks:true,actor:'local-user'}],initialTasks:[
      {id,thread_id:'t',actor:'local-user',title:'页面',status:'ready_for_review',
        result:{snapshot_id:'snap',snapshot_sha256:'digest',summary:'页面已更新'}}]});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('task-list').querySelector('.conv-item').click();
    await get('detail-body').querySelector('.delivery-actions').children[2].click();
    await send(page,'改一下标题');
    assert.equal(get('revision-note').hidden,false);
    assert.equal(get('task-text').value,'改一下标题');
    await send(page,'改一下标题');
    assert.equal(page.posts.at(-1).payload.text,'继续 '+id+'，修改要求：改一下标题');
    assert.equal(get('revision-note').hidden,true);
  });
  await scenario('progress_and_recovery_use_recorded_state', async () => {
    for (const task of [
      {status:'running'},
      {status:'paused',result:{flow_confirmation:'internal-code'},agent_flow:{id:'flow',name:'先确认',cursor:1,
        status:'waiting',nodes:[{name:'分析师'},{name:'人工确认'}],outputs:['核对原方案']}},
      {status:'blocked',error:'Context budget exceeded'},
      {status:'failed',error:'worker model HTTP 402'}]) {
      const page = mountDashboard(true,{models:true,initialTasks:[{id:'t',title:'验收',attempt:1,...task}]});
      const get = id => page.elements.get(id);
      await page.settle(); await get('task-list').querySelector('.conv-item').click();
      const body = get('detail-body');
      if (task.status === 'running') {
        assert.ok(contains(body.querySelector('.phase-current'),'执行任务'));
        assert.ok(contains(body.querySelector('.phase-later'),'查看结果'));
      } else if (task.status === 'paused') {
        assert.ok(contains(body,'等待确认'));
        assert.ok(contains(body,'核对原方案'));
        assert.equal(get('resume-task').textContent,'确认并继续');
        assert.ok(!contains(body,'internal-code'));
      } else {
        assert.ok(contains(body,task.status === 'blocked' ? '上下文超出模型容量' : '模型服务额度不足'));
        assert.ok(contains(body.querySelector('.exec-details'),task.error));
      }
    }
  });
  await scenario('extension_directory_and_hook_trial', async () => {
    const extensions={local:true,projects:{'':'未绑定项目'},errors:{},channels:[],
      plugins:{items:[],directory:[]},skills:{items:[]},mcp:{enabled:false,items:[]},
      apps:{items:[{id:'feishu',name:'飞书',description:'消息',features:[]}]},
      hooks:{items:[],revision:'one',templates:{},events:{'ticket.status_changed':['blocked']}}};
    const page=mountDashboard(true,{models:true,flows:{revision:'one',agents:[],flows:[]},extensions});
    const get=id=>page.elements.get(id);
    await page.settle();
    await get('nav-settings').click();
    await page.settle();
    await get('tab-skills').click();
    const tab = i=>get('ext-tabs').children[i].click();
    assert.equal(get('ext-tabs').children.length,5);
    await tab(1);
    assert.ok(contains(get('ext-body'),'飞书'));
    get('ext-search').value='none';
    await get('ext-search').fire('input');
    assert.ok(!contains(get('ext-body'),'飞书'));
    await tab(4);
    const button = label=>get('ext-body').querySelectorAll('.btn').find(b=>b.textContent===label);
    await button('新建 Hook').click();
    await button('试运行').click();
    assert.equal(page.posts.at(-1).payload.action,'trial');
    assert.match(get('ext-message').textContent,/条件匹配/);
    await tab(1);
    assert.equal(get('ext-search').value,'none');
  });

  await scenario('skills_and_agent_trial', async () => {
    const legacy = {id:'reader',name:'分析',permission:'read',provider:'inherit',model:'',instructions:'梳理需求'};
    const flows = {revision:'one',agents:[legacy],flows:[]};
    const skills = {revision:'one',skills:[{id:'testing',name:'测试用例设计',description:'测试',instructions:'覆盖边界',
      source:'builtin',version:'12345678',history:[],used_by:[],files:[]}],
      mcp:[{id:'mcp_docs_lookup',label:'docs',available:true}]};
    const page = mountDashboard(true,{models:true,flows,skills});
    const get = id => page.elements.get(id);
    await page.settle();
    await get('nav-settings').click();
    await page.settle();
    await get('tab-flow').click();
    await get('agent-list').click();
    await page.settle();
    assert.equal(get('agent-advanced').open,false);
    assert.equal(get('agent-test-area').hidden,true);
    await get('flow-save').click();
    assert.deepEqual(page.posts.at(-1).payload.agents[0],legacy);
    get('agent-skill-add').value = 'testing';
    await get('agent-skill-add').fire('change');
    const mode = get('agent-skills').children[0].children[1];
    assert.equal(mode.value,'auto');
    mode.value = 'manual';
    await mode.fire('change');
    await get('agent-library').click();
    await page.settle();
    assert.equal(get('skill-list').children.length,1);
    await get('skill-list').children[0].children[4].children[1].click();
    assert.equal(get('skill-instructions').value,'覆盖边界');
    await get('skill-save').click();
    assert.equal(page.posts.at(-1).payload.copy_from,'testing');
    assert.equal(get('skill-list').children.length,2);
    get('skill-search').value = '副本';
    await get('skill-search').fire('input');
    assert.equal(get('skill-list').children.length,1);
    await get('skill-back').click();
    assert.equal(get('agent-skills').children[0].children[1].value,'manual');
    const tool = get('agent-tools').children[0].children[0];
    tool.checked = false;
    await tool.fire('change');
    assert.equal(get('agent-tools-reset').disabled,false);
    const remote = get('agent-mcp').children[0].children[0];
    remote.checked = true;
    await remote.fire('change');
    get('agent-output').value = '列出边界';
    await get('agent-output').fire('input');
    await get('agent-test').click();
    get('agent-prompt').value = '/测试用例设计 演示';
    await get('agent-run').click();
    assert.ok(contains(get('agent-result'),'测试成功'));
    const trial = page.posts.at(-1).payload.agent;
    assert.deepEqual(trial.skills,[{id:'testing',mode:'manual'}]);
    assert.deepEqual(trial.mcp,['mcp_docs_lookup']);
    assert.ok(!trial.tools.includes('list_files'));
    assert.ok(!trial.tools.includes('write_file'));
    assert.equal(trial.output,'列出边界');
    await get('flow-save').click();
    assert.deepEqual(page.posts.at(-1).payload.agents[0],trial);
    await get('agent-run').click();
    await get('agent-library').click(); await page.settle();
    await get('skill-back').click();
    assert.equal(get('agent-test-area').hidden,false);
    assert.ok(contains(get('agent-result'),'测试成功'));
    assert.equal(get('agent-prompt').value,'/测试用例设计 演示');
    get('agent-output').value = '按优先级输出'; await get('agent-output').fire('input');
    assert.equal(get('agent-stale').hidden,false);
    assert.equal(get('agent-advanced').open,false);
    assert.equal(get('task-flow').value,'');
  });

  await scenario('cross_edit_role_skill_flow_and_one_shot', async () => {
    const role = {id:'reader',name:'分析',permission:'read',provider:'inherit',model:'',instructions:'分析'};
    const flows = {revision:'one',agents:[role,{...role,id:'reviewer',name:'评审',permission:'review'}],
      flows:[{id:'plan',name:'原流程',nodes:[{agent:'reader'}],max_repairs:0}]};
    const skills = {revision:'one',skills:[{id:'demo',name:'已有技能',description:'示例',source:'builtin',
      version:'12345678',history:[],used_by:[],files:[]}],mcp:[]};
    const page = mountDashboard(true,{models:true,flows,skills,holdReceipts:true});
    const get = id => page.elements.get(id);
    const input = async (id,value) => {get(id).value=value; await get(id).fire('input');};
    await page.settle();
    assert.ok(get('task-flow').options.some(o => o.value === 'agent:reader'));
    assert.ok(!get('task-flow').options.some(o => o.value === 'agent:reviewer'));
    await get('nav-settings').click();
    await page.settle();
    await get('tab-models').click();
    await get('library-list').querySelector('.link-action').click();
    assert.equal(get('flow-name').value,'分析');
    await get('agent-links').querySelector('.link-action').click();
    await input('flow-name','流程草稿');
    await get('flow-confirm').click();
    await get('flow-steps').children[0].children.at(-1).click();
    assert.equal(get('flow-name').value,'分析');
    page.confirm(false);
    await get('settings-close').click();
    assert.equal(get('settings').open,true);
    await get('flow-return').click();
    assert.equal(get('flow-name').value,'流程草稿');
    await get('flow-new-agent').click();
    await input('flow-name','文案');
    await input('agent-instructions','写文档');
    await get('agent-create-skill').click();
    await input('skill-name','写作');
    await input('skill-description','规范');
    await input('skill-instructions','检查');
    await get('skill-save').click();
    assert.equal(get('flow-name').value,'文案');
    assert.ok(contains(get('agent-skills'),'写作'));
    await get('flow-save').click();
    const saved = page.posts.at(-1).payload;
    assert.deepEqual(saved.agents.at(-1).skills,[{id:'new',mode:'auto'}]);
    assert.deepEqual(saved.flows,flows.flows);
    assert.equal(get('flow-name').value,'流程草稿');
    assert.equal(get('flow-steps').children.length,3);
    await get('flow-check').click();
    assert.ok(contains(get('flow-report'),'配置检查通过'));
    const checked = page.posts.at(-1).payload;
    assert.equal(checked.revision,'two');
    assert.equal(checked.flow.nodes[2].agent,saved.agents.at(-1).id);
    await get('flow-save').click();
    assert.deepEqual(page.posts.at(-1).payload.flows[0],checked.flow);
    await get('tab-skills').click();
    await page.settle();
    get('skill-target').value='reader';
    await get('skill-list').children[0].children[4].children.at(-1).click();
    assert.equal(get('flow-name').value,'分析');
    await get('flow-save').click();
    assert.deepEqual(page.posts.at(-1).payload.agents[0].skills,[{id:'demo',mode:'auto'}]);
    await get('settings-close').click();
    get('task-flow').value='agent:reader';
    await get('task-flow').fire('change');
    await send(page,'单独分析');
    assert.equal(page.posts.at(-1).payload.agent_flow_id,'agent:reader');
    assert.equal(get('task-flow').value,'');
  });

  await scenario('optional_agent_flows', async () => {
    const flows = {revision:'one', agents:[{id:'reader', name:'分析', permission:'read', provider:'inherit',
      model:'', instructions:'梳理需求'}], flows:[{id:'plan',name:'分析流程',nodes:[{agent:'reader'}],max_repairs:0}]};
    const page = mountDashboard(true, {models:true,flows,holdReceipts:true});
    const get = id => page.elements.get(id);
    await page.settle();
    assert.equal(get('task-flow').value,'');
    await get('nav-settings').click();
    await page.settle();
    await get('tab-flow').click();
    await get('agent-list').click();
    await get('flow-copy').click();
    get('flow-name').value = '编辑角色';
    await get('flow-name').fire('input');
    get('agent-permission').value = 'write';
    await get('agent-permission').fire('change');
    await get('flow-save').click();
    const added = page.posts.at(-1).payload.agents[1];
    assert.equal(added.permission,'write');
    assert.equal(added.instructions,'梳理需求');
    await get('flow-list').click();
    await get('flow-confirm').click();
    get('flow-next').value = added.id;
    await get('flow-add').click();
    await get('flow-steps').children[2].children[3].click();
    await get('flow-save').click();
    assert.deepEqual(page.posts.at(-1).payload.flows[0].nodes,
      [{agent:'reader'}, {agent:added.id}, {confirm:'确认上一步成果'}]);
    await get('settings-close').click();
    get('task-flow').value = 'plan';
    await get('task-flow').fire('change');
    await send(page,'使用分析流程');
    assert.equal(page.posts.at(-1).payload.agent_flow_id,'plan');
    assert.equal(get('task-flow').value,'');
    const plain = mountDashboard(true,{models:true,flows,holdReceipts:true});
    await plain.settle();
    await send(plain,'默认流程');
    assert.equal('agent_flow_id' in plain.posts.at(-1).payload,false);
  });

  await scenario('model_management', async () => {
    const page = mountDashboard(true, {models:true, holdReceipts:true});
    const get = id => page.elements.get(id);
    await page.settle();
    assert.equal(get('task-provider').hidden, false);
    assert.equal(get('task-provider').value, 'deepseek');
    await get('nav-settings').click();
    await get('tab-models').click();
    assert.equal(get('model-pane').hidden, false);
    const [worker, planner] = get('model-rows').querySelectorAll('.model-row');
    worker.children[1].value = 'codex';
    await worker.children[1].fire('change');
    worker.children[2].value = 'test-codex';
    await worker.children[2].fire('input');
    planner.children[2].value = 'deepseek-analysis';
    await planner.children[2].fire('input');
    await get('model-form').requestSubmit();
    const saved = page.posts.at(-1).payload.roles;
    assert.equal(saved.executor.codex, 'test-codex');
    assert.equal(saved.planner.deepseek, 'deepseek-analysis');
    assert.equal(get('task-provider').value, 'codex');
    await get('settings-close').click();
    get('task-provider').value = 'deepseek';
    await get('task-provider').fire('change');
    await send(page, '用当前选择执行');
    assert.equal(page.posts.at(-1).payload.executor_provider, 'deepseek');
    assert.equal(get('task-provider').value, 'codex');
  });
  console.log('PASS dashboard: intake, receipts, recovery, clarification, rounds, review, auth, deletion, projects, navigation, themes, mobile, token and model management');
})().catch(error => { console.error(error); process.exitCode = 1; });
