'use strict';
// 无依赖：直接运行 node --test tests/test_frontend_controls.js。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '../templates/index.html'), 'utf8');
const localPaths = fs.readFileSync(path.join(__dirname, '../static/local-path.js'), 'utf8');
const source = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\r\n/g, '\n')
  .replace(/\{\{ refresh_interval \| round\(3\) \}\}/, '3')
  .replace(/\nloadStarredProjects\(\);\nload\(\);\nresetTimer\(\);/, '\n');
function makeClassList(){
  const classes = new Set();
  return {add(...names){names.forEach(n=>classes.add(n));}, remove(...names){names.forEach(n=>classes.delete(n));},
    toggle(name, force){(force===undefined ? !classes.has(name) : force) ? classes.add(name) : classes.delete(name);},
    contains(name){return classes.has(name);}};
}
function boot(fetch = async () => { throw Error('unexpected fetch'); }, windowExtra = {}, sessionStorage) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {value:'', checked:false, textContent:'', innerHTML:'', disabled:false,
      dataset:{}, style:{}, options:[], querySelectorAll(){return [];}, appendChild(option){this.options.push(option);}, replaceChildren(){this.options=[];},
      setAttribute(name, value){this.dataset['attr_' + String(name).replace(/-/g,'_')] = String(value);},
      classList:makeClassList(), listeners:{},
      addEventListener(type, listener){(this.listeners[type] ||= []).push(listener);},
      dispatchEvent(event){this['on'+event.type]?.(event); for(const listener of this.listeners[event.type] || []) listener(event);},
      click(){this.clickCount=(this.clickCount || 0)+1; if(this.onclick) this.onclick();}});
    const el=nodes.get(id);
    if(!el.trackHTML){
      let markup=el.innerHTML; el.htmlWrites=0; el.trackHTML=true;
      Object.defineProperty(el,'innerHTML',{get:()=>markup,set:value=>{markup=value;el.htmlWrites++;}});
    }
    return el;
  };
  const documentListeners = {};
  const historyCalls = [];
  const location = {pathname: "/", search: ""};
  function historyUpdate(method, url){
    historyCalls.push([method, url]);
    const next = new URL(url, 'http://unit');
    location.pathname = next.pathname; location.search = next.search;
  }
  const history = {
    pushState(state, title, url){ historyUpdate('push', url); },
    replaceState(state, title, url){ historyUpdate('replace', url); },
  };
  const context = vm.createContext({document:{
      getElementById:node,
      createElement:tag=>({tagName:tag.toUpperCase(), value:'', textContent:'', dataset:{}}),
      addEventListener(type, listener){(documentListeners[type] ||= []).push(listener);},
      body:{classList:makeClassList()},
    }, window:{confirm:()=>true, location, history, ...windowExtra},
    localStorage:{getItem(){return null;}}, sessionStorage, fetch, AbortController, setTimeout, clearTimeout,
    setInterval(){}, clearInterval(){}, console});
  vm.runInContext(localPaths, context);
  vm.runInContext(source, context);
  return {node, run: s => vm.runInContext(s, context), context, documentListeners,
          historyCalls, location};
}
const response = data => ({ok:true, status:200, json:async()=>data});

const SECRET_VERSION = 'a'.repeat(64);
const secretDetail = (over = {}) => ({location:'消息正文', length:40, editable:true,
  snippet:'前文<redacted-token>后文', ...over});
const secretItem = {sid:'sid-a', line:12, rule:'github-token', count:2, editable_count:2,
  linkable:true, version:SECRET_VERSION, details:[secretDetail()]};
const secretReport = (findings = [], incomplete = false) =>
  ({findings, scanned:1, skipped:incomplete ? 1 : 0, incomplete});
const secretProjects = '[{id:"sid-a",project:"/p &?"},{id:"sid-b",project:"/q"}]';
function showSecretProject(b, project = '/p &?'){
  b.context.project = project;
  b.run(`sessions=${secretProjects}; navigate({project,session:null})`);
}

test('密钥报告仅由项目工具栏发起，折叠重开和列表刷新保留报告与搜索框', async () => {
  const calls=[];
  const b=boot(async (url, opts) => {
    if(url==='/projects/secret-scan'){
      calls.push([opts.method, opts.headers['Content-Type'], JSON.parse(opts.body)]);
      return response(secretReport([secretItem, {sid:'<only-id>', line:23, rule:'<unknown-rule>', count:1,
        editable_count:0, linkable:false, version:SECRET_VERSION, details:[]}], true));
    }
    if(url==='/sessions') return response([{id:'sid-a',project:'/p &?',title:'updated'}]);
    throw Error('unexpected fetch');
  });
  showSecretProject(b);
  assert.match(b.node('main').innerHTML, /密钥检查/);
  assert.match(b.node('main').innerHTML, /检查不改记录；替换仅在你确认后修改所选命中/);
  assert.equal(b.node('secrettoggle').dataset.attr_aria_expanded,'false');
  const search=b.node('sessionquery'), input=search.oninput, writes=b.node('main').htmlWrites;
  assert.deepEqual(calls, []);
  await b.node('secrettoggle').onclick();
  assert.deepEqual(calls,[['POST','application/json',{project:'/p &?'}]]);
  assert.equal(b.node('secrettoggle').dataset.attr_aria_expanded,'true');
  assert.match(b.node('secretstatus').textContent,/部分完成/);
  assert.match(b.node('secretfindings').innerHTML,/href="\/p\/%2Fp%20%26%3F\/s\/sid-a\?secret-check=1"/);
  assert.match(b.node('secretfindings').innerHTML,/12.*GitHub.*2 次/);
  assert.match(b.node('secretfindings').innerHTML,/&lt;only-id&gt;/);
  assert.doesNotMatch(b.node('secretfindings').innerHTML,/unknown-rule|href="[^\"]*only-id/);
  b.node('secrettoggle').onclick();
  assert.equal(b.node('secretreport').hidden,true);
  b.node('secrettoggle').onclick();
  assert.equal(b.node('secretreport').hidden,false);
  search.value='update'; search.oninput();
  const resultWrites=b.node('secretfindings').htmlWrites;
  await b.run('load()');
  assert.equal(calls.length,1);
  assert.equal(b.node('main').htmlWrites,writes);
  assert.equal(b.node('secretfindings').htmlWrites,resultWrites);
  assert.equal(search.oninput,input);
  assert.equal(search.value,'update');
  b.node('secretfindings').onclick({target:{closest:() => ({dataset:{secretSid:'sid-a'}})},preventDefault(){}});
  assert.equal(b.historyCalls.at(-1)[1],'/p/%2Fp%20%26%3F/s/sid-a?secret-check=1');
});

test('密钥报告切项目保留各自在途检查，旧面板不能重试，错误可重试', async () => {
  const pending=[];
  const b=boot((url, opts) => {
    if(url!=='/projects/secret-scan') return Promise.reject(Error('unexpected fetch'));
    return new Promise(resolve => pending.push({project:JSON.parse(opts.body).project, resolve}));
  });
  b.context.setTimeout=()=>0;
  showSecretProject(b);
  const a=b.node('secrettoggle').onclick();
  const oldRetry=b.node('secretretry').onclick;
  oldRetry(); oldRetry();
  assert.deepEqual(pending.map(x=>x.project),['/p &?']);
  showSecretProject(b,'/q');
  assert.equal(b.node('secretreport').hidden,true);
  const other=b.node('secrettoggle').onclick();
  showSecretProject(b);
  assert.match(b.node('secretstatus').textContent,/正在检查/);
  const retry=b.node('secretretry').onclick;
  retry();
  assert.deepEqual(pending.map(x=>x.project),['/p &?','/q']);
  pending[1].resolve(response(secretReport())); await other;
  assert.equal(b.node('secretretry').dataset.attr_aria_disabled,'true');
  assert.match(b.node('secretstatus').textContent,/正在检查/);
  assert.doesNotMatch(b.node('secretfindings').innerHTML,/sid-a/);
  pending[0].resolve(response(secretReport([secretItem]))); await a;
  assert.match(b.node('secretstatus').textContent,/检查完成/);
  assert.match(b.node('secretfindings').innerHTML,/sid-a/);
  assert.equal(b.node('secretretry').dataset.attr_aria_disabled,'false');
  oldRetry();
  assert.equal(pending.length,2);
  const newer=retry();
  pending[2].resolve({ok:false,status:429,json:async()=>({error:'SERVER RAW'})}); await newer;
  assert.match(b.node('secretstatus').textContent,/稍后重试/);
  assert.doesNotMatch(b.node('secretstatus').textContent,/SERVER RAW/);
  const failed=retry();
  pending[3].resolve({ok:false,status:500,json:async()=>({error:'SERVER RAW'})}); await failed;
  assert.match(b.node('secretstatus').textContent,/检查失败/);
  assert.doesNotMatch(b.node('secretstatus').textContent,/SERVER RAW/);
  const final=retry();
  pending[4].resolve(response(secretReport([],true))); await final;
  assert.match(b.node('secretstatus').textContent,/部分完成/);
  assert.doesNotMatch(b.node('secretstatus').textContent,/未发现/);
  showSecretProject(b,'/q');
  assert.match(b.node('secretstatus').textContent,/未发现/);
});

test('密钥报告在途关闭和重开不另发检查，关闭期间完成也保留结果', async () => {
  const pending=[];
  const b=boot(url => url==='/projects/secret-scan' ? new Promise(resolve=>pending.push(resolve))
    : Promise.reject(Error('unexpected fetch')));
  b.context.setTimeout=()=>0;
  showSecretProject(b);
  const toggle=b.node('secrettoggle').onclick;
  const scan=toggle();
  toggle(); toggle();
  assert.equal(pending.length,1);
  assert.match(b.node('secretstatus').textContent,/正在检查/);
  toggle();
  pending[0](response(secretReport([secretItem]))); await scan;
  assert.equal(b.node('secretreport').hidden,true);
  toggle();
  assert.equal(pending.length,1);
  assert.match(b.node('secretstatus').textContent,/检查完成/);
  assert.match(b.node('secretfindings').innerHTML,/sid-a/);
});

test('密钥报告展示可折叠打码详情与可替换条件', async () => {
  const report = secretReport([
    {...secretItem, count:3, editable_count:2,
      details:[secretDetail({location:'工具参数', length:51,
        snippet:'前文 <b>x</b> & <redacted-token>\n后文'})]},
    {sid:'sid-b', line:2, rule:'private-key', count:1, editable_count:0, linkable:true,
      version:SECRET_VERSION, details:[secretDetail({location:'工具结果', length:12, editable:false,
        snippet:'<redacted-private-key>'})]},
    {sid:'sid-c', line:4, rule:'<script>alert(1)</script>', count:1, editable_count:1, linkable:false,
      version:SECRET_VERSION, details:[]},
  ]);
  const b = boot(async url => url === '/projects/secret-scan' ? response(report)
    : Promise.reject(Error('unexpected fetch')));
  showSecretProject(b);
  await b.node('secrettoggle').onclick();
  const html = b.node('secretfindings').innerHTML;
  assert.match(html, /<details class="fold secret-details"><summary>详情（1）<\/summary>/);
  assert.match(html, /工具参数 · 51 字符/);
  assert.match(html, /前文 &lt;b&gt;x&lt;\/b&gt; &amp; &lt;redacted-token&gt;\n后文/);
  assert.doesNotMatch(html, /<b>x<\/b>/);
  assert.match(html, /另有 2 处未展开/);
  assert.match(html, /工具结果 · 12 字符 · 不可改写/);
  assert.equal((html.match(/data-secret-replace-index/g) || []).length, 1);
  assert.match(html, /命中不可安全改写，无法替换/);
  assert.match(html, /会话身份不唯一，无法在此替换/);
  assert.doesNotMatch(html, /script|unknown-rule/);
});

test('密钥替换需确认，请求带版本且成功后重新检查', async () => {
  const confirms = [], replaceCalls = [], scanCalls = [];
  let allowConfirm = false, finishReplace = null;
  const b = boot(async (url, opts) => {
    if(url === '/projects/secret-scan'){
      scanCalls.push(JSON.parse(opts.body));
      return response(scanCalls.length === 1 ? secretReport([secretItem]) : secretReport([]));
    }
    if(url === '/projects/secret-replace'){
      replaceCalls.push({method: opts.method, headers: opts.headers, body: JSON.parse(opts.body)});
      return new Promise(resolve => { finishReplace = resolve; });
    }
    throw Error('unexpected fetch ' + url);
  }, {confirm: msg => { confirms.push(msg); return allowConfirm; }});
  showSecretProject(b);
  await b.node('secrettoggle').onclick();
  assert.equal(scanCalls.length, 1);
  const clickReplace = () => b.node('secretfindings').onclick({
    target: {closest: sel => sel === '[data-secret-replace-index]'
      ? {dataset:{secretReplaceIndex:'0'}} : null},
    preventDefault(){}});
  await clickReplace();
  assert.equal(confirms.length, 1);
  assert.match(confirms[0], /sid-a/);
  assert.match(confirms[0], /第 12 行/);
  assert.match(confirms[0], /GitHub 令牌/);
  assert.match(confirms[0], /2 处可改写命中/);
  assert.match(confirms[0], /不可撤回/);
  assert.match(confirms[0], /吊销或轮换/);
  assert.equal(replaceCalls.length, 0);
  assert.equal(scanCalls.length, 1);
  allowConfirm = true;
  const pending = clickReplace();
  await flush();
  assert.equal(replaceCalls.length, 1);
  assert.equal(replaceCalls[0].method, 'POST');
  assert.equal(replaceCalls[0].headers['Content-Type'], 'application/json');
  assert.deepEqual(replaceCalls[0].body, {project:'/p &?', sid:'sid-a', line:12,
    rule:'github-token', version:SECRET_VERSION});
  assert.match(b.node('secretfindings').innerHTML, /data-secret-replace-index="0"[^>]*disabled/);
  assert.equal(b.node('secretretry').dataset.attr_aria_disabled, 'true');
  await clickReplace();
  assert.equal(replaceCalls.length, 1);
  assert.equal(confirms.length, 2);   // 第二次点击在请求中直接返回，不再弹确认
  await b.node('secretretry').onclick();
  assert.equal(scanCalls.length, 1);  // 替换进行中不能启动并发重扫
  finishReplace(response({status:'changed', counts:{'github-token':2}}));
  await pending;
  assert.equal(scanCalls.length, 2);
  assert.match(b.node('secretstatus').textContent, /未发现疑似密钥/);
  assert.match(b.node('secretstatus').textContent, /已替换 2 处命中/);
  assert.doesNotMatch(b.node('secretfindings').innerHTML, /sid-a/);
});

test('密钥替换失败在行内提示且不自动重扫', async () => {
  let mode = 'stale', scanCalls = 0, replaceCalls = 0;
  const replies = {
    stale: [409, {status:'stale'}],
    invalid: [409, {status:'invalid'}],
    notFound: [404, {status:'not_found'}],
    busy: [423, {status:'busy'}],
    unsupported: [501, {status:'unsupported'}],
    failed: [500, {status:'failed'}],
    tooMany: [429, {error:'RAW'}],
  };
  const b = boot(async url => {
    if(url === '/projects/secret-scan'){
      scanCalls++;
      return response(secretReport([secretItem]));
    }
    if(url === '/projects/secret-replace'){
      replaceCalls++;
      const [status, body] = replies[mode];
      return {ok: false, status, json: async () => body};
    }
    throw Error('unexpected fetch ' + url);
  });
  showSecretProject(b);
  await b.node('secrettoggle').onclick();
  const clickReplace = async () => {
    await b.node('secretfindings').onclick({
      target: {closest: sel => sel === '[data-secret-replace-index]'
        ? {dataset:{secretReplaceIndex:'0'}} : null},
      preventDefault(){}});
  };
  for(const [m, pattern] of [
    ['stale', /已变化/], ['invalid', /无法安全改写/], ['notFound', /不存在/], ['busy', /活跃进程/],
    ['unsupported', /不支持安全替换/], ['failed', /替换失败/], ['tooMany', /稍后重试/],
  ]){
    mode = m;
    await clickReplace();
    assert.match(b.node('secretfindings').innerHTML, pattern);
    assert.doesNotMatch(b.node('secretfindings').innerHTML, /RAW/);
  }
  assert.equal(scanCalls, 1);
  assert.equal(replaceCalls, 7);
});

test('切换项目后旧替换响应不污染当前报告', async () => {
  const pending = [];
  const b = boot(async (url, opts) => {
    if(url === '/projects/secret-scan'){
      const body = JSON.parse(opts.body);
      const row = {...secretItem, sid: body.project === '/p &?' ? 'sid-a' : 'sid-b'};
      return response(secretReport([row]));
    }
    if(url === '/projects/secret-replace')
      return new Promise(resolve => pending.push(resolve));
    throw Error('unexpected fetch ' + url);
  });
  showSecretProject(b);
  await b.node('secrettoggle').onclick();
  const oldReplace = b.node('secretfindings').onclick({
    target: {closest: sel => sel === '[data-secret-replace-index]'
      ? {dataset:{secretReplaceIndex:'0'}} : null},
    preventDefault(){}});
  await flush();
  assert.equal(pending.length, 1);
  showSecretProject(b, '/q');
  await b.node('secrettoggle').onclick();
  assert.match(b.node('secretfindings').innerHTML, /sid-b/);
  const statusBefore = b.node('secretstatus').textContent;
  pending[0](response({status:'changed', counts:{'github-token':1}}));
  await oldReplace;
  assert.equal(pending.length, 1);
  assert.match(b.node('secretfindings').innerHTML, /sid-b/);
  assert.doesNotMatch(b.node('secretfindings').innerHTML, /sid-a/);
  assert.equal(b.node('secretstatus').textContent, statusBefore);
});

test('密钥徽标仅按列表和快照分组，增量提示遇到在途列表只补一次且不刷新会话', async () => {
  const pending=[], timers=new Map(), listeners=new Map();
  const b=boot(url => {
    if(url==='/sessions') return new Promise(resolve=>pending.push(resolve));
    return Promise.reject(Error('unexpected fetch'));
  }, {EventSource:class {addEventListener(type,cb){listeners.set(type,cb);} close(){}}});
  b.context.setTimeout=(cb, delay)=>{const key=Symbol(); timers.set(key,{cb,delay}); return key;};
  b.context.clearTimeout=key=>timers.delete(key);
  function tick(){ const [key,t]=[...timers].find(([,t])=>t.delay<=3000); timers.delete(key); t.cb(); }
  b.run('const refreshes=[]; renderConversation=(...args)=>refreshes.push(args); view={project:"/p",session:"sid-a"};');
  const load=b.run('load()');
  const event=listeners.get('project_secret_detected');
  assert.equal(typeof event,'function');
  event({data:'{"type":"project_secret_detected","seq":1}'});
  tick(); // 定时器先于旧 /sessions 返回
  event({data:'{"type":"project_secret_detected","seq":2}'});
  assert.equal(pending.length,1);
  pending[0](response([{id:'sid-a',project:'/p',project_secret_detected:false}])); await load;
  tick();
  assert.equal(pending.length,2);
  const snapshot=[{id:'sid-a',project:'/p',project_secret_detected:true},{id:'sid-b',project:'/q',project_secret_detected:false}];
  b.context.snapshot=snapshot;
  b.run('onGlobalSse({data:JSON.stringify({type:"snapshot",seq:3,data:{sessions:snapshot}})})');
  pending[1](response([{id:'stale',project:'/wrong',project_secret_detected:true}])); await flush();
  assert.equal(b.run('refreshes.length'),2,'只有初始列表和快照走正常渲染');
  const sidebar=b.node('projs').innerHTML;
  assert.match(sidebar,/data-cwd="\/p"[\s\S]*发现疑似密钥[\s\S]*data-cwd="\/q"/);
  assert.doesNotMatch(sidebar,/data-cwd="\/q"[\s\S]*发现疑似密钥|wrong/);
  event({data:'{"type":"project_secret_detected","seq":4}'}); tick();
  pending[2](response(snapshot)); await flush();
  assert.equal(b.run('refreshes.length'),2,'命中触发的有效列表响应也不能刷新会话');
  assert.equal([...timers.values()].filter(t=>t.delay<=3000).length,0);
});

test('密钥报告直链和子代理导航始终使用项目限制，不接裸会话控制及流式内容', async () => {
  const requests=[], streams=[];
  const detail=({parent=false}={})=>({id:parent?'sid':'sid::agent-a',parent_id:parent?null:'sid',
    is_subagent:!parent,project:'/p &?',cwd:'/p &?',report_readonly:true,
    state:'idle',title:'合成会话',tokens:{},tool_uses:{},subagents:[],tasks:[]});
  let pageSid='sid';
  const page=({start=0,end=1,generation=1,messages=[]}={})=>
    ({id:pageSid,project:'/p &?',report_readonly:true,start,end,total:end,generation,messages,size:end*10,has_more:start>0});
  const m={role:'assistant',ts:1,parts:[{type:'tool',name:'Bash',tool_use_id:'t',result:{kind:'text',text:'文本',full_ref:'ref+'}},
    {type:'tool',name:'Read',tool_use_id:'pending'}]};
  let mode='initial';
  const b=boot(async url=>{
    requests.push(url);
    const u=new URL(url,'http://unit');
    if(u.pathname==='/sessions/sid') return response(detail({parent:true}));
    if(u.pathname==='/sessions/sid%3A%3Aagent-a') return response(detail());
    if(!u.pathname.endsWith('/messages')) throw Error('unexpected fetch ' + url);
    pageSid=decodeURIComponent(u.pathname.split('/')[2]);
    if(mode==='missing') return {ok:false,status:409,json:async()=>({error:'RAW ERROR'})};
    if(u.searchParams.has('before')) return response(page({end:2,messages:[]}));
    if(mode==='changed' && u.searchParams.has('from')) return response(page({generation:2}));
    const next={role:'user',ts:2,parts:[{type:'text',text:'following'}]};
    if(u.searchParams.get('from')==='2') return response(page({end:3,messages:[next]}));
    if(u.searchParams.get('from')==='1') return response(page({end:3,messages:[m,next]}));
    return response(page({start:1,end:2,generation:mode==='changed'?2:1,messages:[m]}));
  },{EventSource:class {constructor(url){streams.push(url);} close(){} addEventListener(){}}});
  b.location.pathname='/p/%2Fp%20%26%3F/s/sid'; b.location.search='?secret-check=1';
  b.run('sessions=[{id:"sid",project:"/p &?"}]; onPopState()'); await flush();
  assert.deepEqual(streams,['/events']);
  assert.match(b.node('main').innerHTML,/只读/);
  assert.doesNotMatch(b.node('main').innerHTML,/sendbtn|interactions|interruptedbox|intbtn/);
  assert.match(b.node('conv').innerHTML,/tool-result\?ref=ref%2B&amp;project=%2Fp%20%26%3F/);
  b.run(`onGlobalSse({data:JSON.stringify({type:"turn_delta",session:"sid",data:{text:"OTHER PROJECT"}})});
         onGlobalSse({data:JSON.stringify({type:"snapshot",session:"sid",data:{session:{id:"sid",title:"OTHER PROJECT"},live:{text:"OTHER PROJECT"}}})});`);
  assert.equal(b.run('liveText'), '');
  assert.equal(b.run('convState.detail.title'), '合成会话');
  await b.run('renderConversation("sid",false)');
  assert.ok(requests.includes('/sessions/sid/messages?from=2&limit=500&reconcile=pending&project=%2Fp%20%26%3F'));
  assert.ok(requests.some(url=>url.includes('/messages?from=1&limit=500&project=')));
  await b.run('loadEarlier()');
  assert.ok(requests.some(url=>url.includes('/messages?before=1&limit=100&project=')));
  mode='changed'; await b.run('renderConversation("sid",false)');
  assert.ok(requests.filter(url=>url.includes('/messages?limit=100&project=')).length>=2);
  b.run('handleConvClick({target:{closest:sel=>sel==="[data-open-subagent]" ? {dataset:{openSubagent:"sid::agent-a"}} : null}})');
  await flush();
  assert.match(b.historyCalls.at(-1)[1], /sid::agent-a\?secret-check=1$/);
  b.node('openparent').onclick(); await flush();
  assert.match(b.historyCalls.at(-1)[1], /\/sid\?secret-check=1$/);
  assert.ok(requests.every(url=>/^\/sessions\/[^/?]+(?:\/messages)?\?.*project=%2Fp%20%26%3F/.test(url)));
  mode='missing'; await b.run('renderConversation("sid",false)');
  assert.match(b.node('conv').innerHTML,/无法在该项目中打开/);
  assert.doesNotMatch(b.node('conv').innerHTML,/RAW ERROR|following/);
  assert.deepEqual(streams,['/events']);
});
test('密钥报告拒绝忽略项目参数的旧服务，不显示它返回的正文', async () => {
  for(const scopedDetail of [false,true]){
    const b=boot(async url=>{
      if(url.startsWith('/sessions/sid/messages?')) return response({id:'sid',start:0,end:1,total:1,size:10,has_more:false,
        messages:[{role:'user',ts:1,parts:[{type:'text',text:'OTHER PROJECT TEXT'}]}]});
      if(url.startsWith('/sessions/sid?')) return response(scopedDetail
        ? {id:'sid',project:'/scope',report_readonly:true,title:'Scoped detail',state:'idle'}
        : {id:'sid',project:'/elsewhere',title:'OTHER PROJECT TITLE',state:'idle'});
      throw Error('unexpected fetch');
    });
    b.run('view={project:"/scope",session:"sid",secretCheck:true};');
    await b.run('renderConversation("sid",false)');
    assert.match(b.node('main').innerHTML,/无法在该项目中打开/);
    assert.doesNotMatch(b.node('main').innerHTML+b.node('conv').innerHTML,/OTHER PROJECT/);
  }
});

test('密钥只读页只用合法的父 SID 和十六进制代理 ID 生成子代理入口', () => {
  const b=boot();
  b.run('view={project:"/p",session:"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",secretCheck:true}; convState.id=view.session');
  assert.doesNotMatch(b.run('agentCardHtml({name:"Agent",result:{agent_id:"../../invalid"}})'),/data-open-subagent/);
  const valid=b.run('agentCardHtml({name:"Agent",result:{agent_id:"ab12F"}})');
  assert.match(valid,/data-open-subagent="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa::agent-ab12F"/);
  b.run('convState.id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa::agent-abc"');
  assert.doesNotMatch(b.run('agentCardHtml({name:"Agent",result:{agent_id:"ab12F"}})'),/data-open-subagent/);
});

test('现有会话 Enter 发送一次，Shift 与 IME Enter 不发送', async () => {
  const requests=[];
  const b=boot(async(url, opts={})=>{
    requests.push([url, opts.method]);
    if(url==='/sessions/sid/message') return {ok:true,status:202,json:async()=>({job_id:'job-1'})};
    if(url==='/jobs/job-1') return response({status:'done'});
    return response([]);
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); bindSendBox("sid", {})');
  const box=b.node('msgbox');
  box.value='hello';
  const enter={type:'keydown',key:'Enter',shiftKey:false,isComposing:false,keyCode:13,preventDefault(){this.defaultPrevented=true;}};
  box.dispatchEvent(enter);
  assert.equal(enter.defaultPrevented,true);
  assert.equal(b.node('sendbtn').clickCount,1);
  for(let i=0;i<30;i++) await Promise.resolve();
  assert.equal(requests.filter(([url])=>url==='/sessions/sid/message').length,1);

  for(const event of [
    {type:'keydown',key:'Enter',shiftKey:true,isComposing:false,keyCode:13},
    {type:'keydown',key:'Enter',shiftKey:false,isComposing:true,keyCode:13},
    {type:'keydown',key:'Enter',shiftKey:false,isComposing:false,keyCode:229},
  ]){
    event.preventDefault=()=>{event.defaultPrevented=true;};
    box.dispatchEvent(event);
    assert.notEqual(event.defaultPrevented,true);
  }
  assert.equal(b.node('sendbtn').clickCount,1);
  assert.equal(requests.filter(([url])=>url==='/sessions/sid/message').length,1);

  // 新建会话复用同一个 composer，Enter 也应触发发送按钮
  const fresh=boot();
  fresh.run('bindNewBox({cwd:"/project"})');
  const newEnter={type:'keydown',key:'Enter',shiftKey:false,isComposing:false,keyCode:13,preventDefault(){this.defaultPrevented=true;}};
  fresh.node('msgbox').dispatchEvent(newEnter);
  assert.equal(newEnter.defaultPrevented,true);
  assert.equal(fresh.node('sendbtn').clickCount,1);
});
test('默认审批为全部允许，不再提供工作状态发送开关', () => {
  assert.match(html, /value="full" selected>全部允许/);
  assert.ok(html.indexOf('value="auto"') < html.indexOf('value="ask"'));
  assert.doesNotMatch(html, /forcecb|工作状态下也发送/);
  assert.match(html, /value="xhigh">xhigh/);
  assert.match(html, /value="max">max/);
});
test('刷新时保留已展开的工具与信息折叠状态', () => {
  const b = boot();
  b.run('detailsOpen["tool:t1"]=true');
  const tool = b.run('toolPartHtml({type:"tool",tool_use_id:"t1",name:"Bash",input:"ls"})');
  assert.match(tool, /data-dkey="tool:t1"/);
  assert.match(tool, /data-dkey="tool:t1" open/);
  b.run('detailsOpen["tool:t2"]=false');
  const closed = b.run('toolPartHtml({type:"tool",tool_use_id:"t2",name:"Bash",input:"ls"})');
  assert.doesNotMatch(closed, /data-dkey="tool:t2" open/);

  b.run('detailsOpen["info:sid:tools"]=true');
  const info = b.run('infoHtml({id:"sid",tokens:{},tool_uses:{Bash:1},subagents:[],tasks:[]})');
  assert.match(info, /data-dkey="info:sid:tools" open/);

  b.run('detailsOpen["info:sid:tasks"]=false');
  const tasksClosed = b.run('infoHtml({id:"sid",tokens:{},tool_uses:{},subagents:[],tasks:[{id:"1",subject:"x",status:"pending"}],tasks_total:1,tasks_completed:0})');
  assert.doesNotMatch(tasksClosed, /data-dkey="info:sid:tasks" open/);

  const tasksDefault = b.run('infoHtml({id:"other",tokens:{},tool_uses:{},subagents:[],tasks:[{id:"1",subject:"x",status:"pending"}],tasks_total:1,tasks_completed:0})');
  assert.match(tasksDefault, /data-dkey="info:other:tasks" open/);
});
test('toggle 事件记录 details 展开状态', () => {
  const b = boot();
  const handler = b.documentListeners.toggle[0];
  handler({target:{tagName:'DETAILS', dataset:{dkey:'tool:t1'}, open:true}});
  assert.equal(b.run('detailsOpen["tool:t1"]'), true);
  handler({target:{tagName:'DETAILS', dataset:{dkey:'tool:t1'}, open:false}});
  assert.equal(b.run('detailsOpen["tool:t1"]'), false);
});
test('新建会话与对话复用同一个 composer', () => {
  const b = boot();
  const conv = b.run('composerHtml("conv", {hosted:false})');
  const fresh = b.run('composerHtml("new", {})');
  for(const markup of [conv, fresh]){
    assert.match(markup, /id="msgbox"/);
    assert.match(markup, /id="sendbtn"/);
    assert.match(markup, /model-controls/);
    assert.match(markup, /id="approvalsel"/);
    assert.match(markup, /id="hostcb"/);
  }
  assert.match(fresh, /创建并发送/);
  assert.doesNotMatch(conv, /forcecb/);
});
test('新建会话托管时把审批模式提交给 /hosted', async () => {
  const requests=[];
  const b=boot(async (url, opts={})=>{
    if(url.startsWith('/cc-switch?')) return response({model_options:[]});
    if(url==='/hosted'){
      requests.push(JSON.parse(opts.body));
      return {ok:false,status:500,json:async()=>({error:'stop'})};
    }
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  b.node('msgbox').value='hello';
  b.node('hostcb').checked=true;
  b.node('approvalsel').value='full';
  await b.node('sendbtn').onclick();
  assert.deepEqual(requests,[{cwd:'/project',text:'hello',profile:null,model:null,approval:'full',effort:'default'}]);
});
test('运行/排队中仍可发送，只有提交中的防重复点击会禁用', () => {
  const b = boot();
  b.run('curPanel={type:"conv",key:"sid"}');
  for(const status of ['running', 'queued']){
    b.run(`sendJobs["sid"]={status:${JSON.stringify(status)}}`);
    b.run('updateSendSt("sid")');
    assert.equal(b.node('sendbtn').disabled, false, status + ' 不应禁用发送');
  }
  b.run('sendJobs["sid"]={status:"sending"}');
  b.run('updateSendSt("sid")');
  assert.equal(b.node('sendbtn').disabled, true, '提交中应防重复点击');
  // 新建会话在拿到 sid 前不能连续发送，否则会创建多个新会话
  b.run('curPanel={type:"new",key:"/project"}; sendJobs["new:/project"]={status:"running"}');
  b.run('updateSendSt("new:/project")');
  assert.equal(b.node('sendbtn').disabled, true);
});
test('消息接口失败时会话框架仍渲染并提示重试，恢复后自动补齐', async () => {
  let failMessages = true;
  const b = boot(async url => {
    if (url === '/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',selected_model:null,
      tokens:{},tool_uses:{},user_msgs:0,assistant_msgs:0,subagents:[],tasks:[]});
    if (url.startsWith('/sessions/sid/messages')){
      if (failMessages) return {ok:false,status:502,json:async()=>({error:'bad gateway'})};
      return response({size:10,total:1,end:1,start:0,has_more:false,
        messages:[{role:'user',ts:1,parts:[{type:'text',text:'hi'}]}]});
    }
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  for(let i=0;i<30;i++) await Promise.resolve();
  // 框架（头部/发送框）不受消息失败影响，消息区内联报错并承诺自动重试
  assert.match(b.node('main').innerHTML, /conv-top/);
  assert.match(b.node('conv').innerHTML, /消息加载失败/);
  // 下一轮刷新自动重试成功后消息补齐
  failMessages = false;
  b.run('renderConversation("sid",false)');
  for(let i=0;i<30;i++) await Promise.resolve();
  assert.match(b.node('conv').innerHTML, /hi/);
});
test('项目会话列表保留 local 配置，对话详情不显示或绑定 local 控件', async () => {
  const list=boot();
  list.run('renderSessionList({cwd:"/project",sessions:[],out:0})');
  assert.match(list.node('main').innerHTML,/ccpanel/);
  assert.match(list.node('main').innerHTML,/cc-switch 配置/);
  assert.equal(list.node('ccpanel').ccPanel,'list:/project');

  const requests=[];
  const detail=boot(async url=>{
    requests.push(url);
    if(url==='/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',selected_model:null,
      tokens:{},tool_uses:{},user_msgs:0,assistant_msgs:0,subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({size:1,messages:[]});
    if(url==='/cc-switch?cwd=%2Fproject') return response({model_options:[{name:'团队 Sonnet',model:'vendor-sonnet'}]});
    throw Error('unexpected fetch ' + url);
  });
  detail.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  for(let i=0;i<30;i++) await Promise.resolve();
  assert.doesNotMatch(detail.node('main').innerHTML,/ccpanel|cc-switch 配置/);
  assert.equal(detail.node('ccpanel').ccPanel,undefined);
  assert.match(detail.node('main').innerHTML,/model-controls/);
  assert.ok(requests.includes('/cc-switch?cwd=%2Fproject'));
});
test('新建会话不显示或绑定项目 local 控件，列表仍保留 local 配置', async () => {
  const requests=[];
  const b=boot(async url=>{
    requests.push(url);
    if(url==='/cc-switch?cwd=%2Fproject') return response({model_options:[]});
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  for(let i=0;i<12;i++) await Promise.resolve();
  assert.doesNotMatch(b.node('main').innerHTML,/ccpanel|cc-switch 配置/);
  assert.equal(b.node('ccpanel').ccPanel,undefined);
  assert.ok(requests.includes('/cc-switch?cwd=%2Fproject'));

  b.run('renderSessionList({cwd:"/project",sessions:[],out:0})');
  assert.match(b.node('main').innerHTML,/ccpanel|cc-switch 配置/);
  assert.equal(b.node('ccpanel').ccPanel,'list:/project');
});

test('会话模型控件保留默认和自定义，但不硬编码常规模型', () => {
  const b = boot();
  const controls = b.run('modelControlsHtml()');
  assert.match(controls, /默认（清除 Web 覆盖）/);
  assert.match(controls, /自定义模型 ID/);
  assert.match(controls, /aria-label="模型选择"/);
  assert.doesNotMatch(controls, /Web 选择|Web 模型选择/);
  assert.doesNotMatch(controls, /<option value="(?:opus|sonnet|haiku)">/);
});

test('模型和思考默认选项显示实际默认值', () => {
  const b = boot();
  b.run('curPanel={type:"conv",key:"sid"}');
  const modelSel = b.node('modelsel');
  modelSel.options = [{value:'default', textContent:'默认（清除 Web 覆盖）'},
                      {value:'custom', textContent:'自定义 ID'}];
  const effortSel = b.node('effortsel');
  effortSel.options = [{value:'default', textContent:'默认'}, {value:'high', textContent:'high'}];
  b.run('applyComposerDefaults("sid", {default_model:"m-1", default_effort:"high", default_effort_known:true})');
  assert.equal(modelSel.options[0].textContent, '默认（m-1）');
  assert.equal(effortSel.options[0].textContent, '默认（high）');
  b.run('applyComposerDefaults("sid", {default_model:null, default_effort:null, default_effort_known:true})');
  assert.equal(modelSel.options[0].textContent, '默认（清除 Web 覆盖）');
  assert.equal(effortSel.options[0].textContent, '默认（模型默认）');
  b.run('applyComposerDefaults("sid", {default_effort_known:false})');
  assert.equal(effortSel.options[0].textContent, '默认');
});

test('会话页 /cc-switch 响应不覆盖详情里的默认值，新建页仍采用', async () => {
  const b = boot(async url => {
    if(url.startsWith('/cc-switch?'))
      return response({model_options:[], default_model:null, default_effort:null});
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}');
  const effortSel = b.node('effortsel');
  effortSel.options = [{value:'default', textContent:'默认'}, {value:'high', textContent:'high'}];
  b.run('applyComposerDefaults("sid", {default_model:"host-model", default_effort:"high", default_effort_known:true})');
  await b.run('loadModelOptions("sid", "/project")');
  assert.equal(b.node('modelsel').options[0].textContent, '默认（host-model）');
  assert.equal(effortSel.options[0].textContent, '默认（high）');

  const fresh = boot(async url => {
    if(url.startsWith('/cc-switch?'))
      return response({model_options:[], default_model:"arg-model", default_effort:"low"});
    throw Error('unexpected fetch ' + url);
  });
  fresh.run('view={project:"/p",session:null,new:true}; curPanel={type:"new",key:"/p"}');
  const freshEffort = fresh.node('effortsel');
  freshEffort.options = [{value:'default', textContent:'默认'}, {value:'low', textContent:'low'}];
  await fresh.run('loadModelOptions("new:/p", "/p")');
  assert.equal(fresh.node('modelsel').options[0].textContent, '默认（arg-model）');
  assert.equal(freshEffort.options[0].textContent, '默认（low）');
});

test('profile 名称安全显示，选择后只将模型 ID POST 到偏好接口', async () => {
  const requests=[];
  const b=boot(async(url, opts)=>{requests.push([url, JSON.parse(opts.body)]); return response({selected_model:'vendor-sonnet'});});
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); updateModelOptions("sid", [{name:"团队 Sonnet",model:"vendor-sonnet"}]);');
  const select=b.node('modelsel');
  assert.deepEqual(select.options.map(option=>[option.textContent, option.value, option.dataset.kind, option.dataset.model]), [
    ['默认（清除 Web 覆盖）','default','default',undefined],
    ['团队 Sonnet','profile:0','profile','vendor-sonnet'],
    ['自定义 ID','custom','custom',undefined],
  ]);
  b.run('bindModel("sid", null)');
  select.value='profile:0';
  select.onchange();
  for(let i=0;i<8;i++) await Promise.resolve();
  assert.deepEqual(requests, [['/sessions/sid/model',{model:'vendor-sonnet'}]]);
  assert.equal(b.run('modelDraft("sid").value'),'vendor-sonnet');
});

test('四系列选项显示模型值，相同 ID 的不同系列仍可见并提交真实 ID', async () => {
  const requests=[];
  const b=boot(async(url, opts)=>{requests.push([url,JSON.parse(opts.body)]); return response({});});
  b.run(`curPanel={type:"conv",key:"sid"}; modelDraft("sid", null);
    updateModelOptions("sid", [
      {name:"团队 · Opus: shared-id",model:"shared-id"},
      {name:"团队 · Sonnet: shared-id",model:"shared-id"},
      {name:"团队 · Haiku: fast-id",model:"fast-id"},
      {name:"团队 · Fable: reasoning-id",model:"reasoning-id"}
    ]); bindModel("sid", null);`);
  const select=b.node('modelsel');
  assert.deepEqual(select.options.filter(o=>o.dataset.kind==='profile').map(o=>o.textContent), [
    '团队 · Opus: shared-id','团队 · Sonnet: shared-id','团队 · Haiku: fast-id','团队 · Fable: reasoning-id',
  ]);
  select.value='profile:3';
  select.onchange();
  for(let i=0;i<8;i++) await Promise.resolve();
  assert.deepEqual(requests, [['/sessions/sid/model',{model:'reasoning-id'}]]);
});

test('profile ID 与自定义选择使用独立 key，选择恢复及自定义提交不混淆', async () => {
  const requests=[];
  const b=boot(async(url, opts={})=>{
    requests.push([url, opts.body ? JSON.parse(opts.body) : null]);
    return response({selected_model: JSON.parse(opts.body || '{}').model});
  });
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); updateModelOptions("sid", [{name:"特殊profile",model:"__custom_model__"}]); bindModel("sid", null)');
  const select=b.node('modelsel');
  const profile=select.options.find(option=>option.textContent==='特殊profile');
  const custom=select.options.find(option=>option.textContent==='自定义 ID');
  assert.ok(profile);
  assert.notEqual(profile.value, '__custom_model__');
  assert.notEqual(profile.value, custom.value);
  select.value=profile.value;
  select.onchange();
  for(let i=0;i<8;i++) await Promise.resolve();
  assert.deepEqual(requests.at(-1), ['/sessions/sid/model',{model:'__custom_model__'}]);
  b.run('bindModel("sid", "__custom_model__")');
  assert.equal(select.value, profile.value);
  assert.equal(select.options.find(option=>option.value===select.value)?.textContent, '特殊profile');

  select.value=custom.value;
  select.onchange();
  b.node('modelcustom').value='my-custom';
  b.node('modelcustom').oninput();
  b.node('modelcustom').onchange();
  for(let i=0;i<8;i++) await Promise.resolve();
  assert.deepEqual(requests.at(-1), ['/sessions/sid/model',{model:'my-custom'}]);
  assert.ok(requests.every(([,body])=>!body || body.model !== custom.value));
});

test('新建会话从项目 profile 选择后以模型 ID 提交到 /new', async () => {
  const requests=[];
  const b=boot(async(url, opts={})=>{
    if(url.startsWith('/cc-switch?')) return response({model_options:[{name:'团队 Sonnet',model:'vendor-sonnet'}]});
    if(url==='/new'){
      requests.push([url,JSON.parse(opts.body)]);
      return {ok:true,status:202,json:async()=>({job_id:'job-1'})};
    }
    if(url==='/jobs/job-1') return response({status:'done'});
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  for(let i=0;i<8;i++) await Promise.resolve();
  const select=b.node('modelsel');
  assert.ok(select.options.some(option=>option.textContent==='团队 Sonnet' && option.dataset.model==='vendor-sonnet'));
  select.value=select.options.find(option=>option.textContent==='团队 Sonnet').value;
  select.onchange();
  b.node('msgbox').value='hello';
  await b.node('sendbtn').onclick();
  assert.deepEqual(requests,[['/new',{cwd:'/project',text:'hello',profile:null,model:'vendor-sonnet'}]]);
});

test('新建会话成功进入详情后仍以 profile 名称显示所选模型', async () => {
  const b=boot(async(url, opts={})=>{
    if(url.startsWith('/cc-switch?')) return response({model_options:[{name:'团队 Sonnet',model:'vendor-model'}]});
    if(url==='/new') return {ok:true,status:202,json:async()=>({job_id:'job-1'})};
    if(url==='/jobs/job-1') return response({status:'done',result_session_id:'sid'});
    if(url==='/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',selected_model:null,
      tokens:{},tool_uses:{},user_msgs:0,assistant_msgs:0,subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({size:1,messages:[]});
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  for(let i=0;i<8;i++) await Promise.resolve();
  const select=b.node('modelsel');
  select.value=select.options.find(option=>option.textContent==='团队 Sonnet').value;
  select.onchange();
  b.node('msgbox').value='hello';
  await b.node('sendbtn').onclick();
  for(let i=0;i<30;i++) await Promise.resolve();
  assert.equal(b.run('view.session'),'sid');
  assert.equal(select.options.find(option=>option.value===select.value)?.textContent,'团队 Sonnet');
  assert.equal(b.node('modelcustom').hidden,true);
});

test('新建会话进入详情后仍显示无 profile 匹配的自定义模型 ID', async () => {
  const b=boot(async(url, opts={})=>{
    if(url.startsWith('/cc-switch?')) return response({model_options:[{name:'团队 Sonnet',model:'vendor-model'}]});
    if(url==='/new') return {ok:true,status:202,json:async()=>({job_id:'job-1'})};
    if(url==='/jobs/job-1') return response({status:'done',result_session_id:'sid'});
    if(url==='/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',selected_model:null,
      tokens:{},tool_uses:{},user_msgs:0,assistant_msgs:0,subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({size:1,messages:[]});
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  for(let i=0;i<8;i++) await Promise.resolve();
  b.node('modelsel').value='custom';
  b.node('modelcustom').value='my-custom-model';
  b.node('modelcustom').oninput();
  b.node('msgbox').value='hello';
  await b.node('sendbtn').onclick();
  for(let i=0;i<30;i++) await Promise.resolve();
  assert.equal(b.run('view.session'),'sid');
  assert.equal(b.node('modelsel').value,'custom');
  assert.equal(b.node('modelcustom').value,'my-custom-model');
});

test('切入 sid 时 profile options 请求仍 pending，/new 与 /hosted 都能恢复所选 profile', async () => {
  for(const useHost of [false,true]){
    let oldOptionsResolve;
    const sent=[]; let ccRequests=0;
    const b=boot(async(url, opts={})=>{
      if(url.startsWith('/cc-switch?')){
        ccRequests++;
        if(ccRequests===1) return new Promise(resolve=>oldOptionsResolve=resolve);
        return response({model_options:[{name:'团队 Sonnet',model:'vendor-model'}]});
      }
      if(url==='/new' || (url==='/hosted' && opts.method==='POST')){
        sent.push([url,JSON.parse(opts.body)]);
        return {ok:true,status:202,json:async()=>({job_id:'job-1',hosted_id:'host-1'})};
      }
      if(url==='/jobs/job-1') return response({status:'done',result_session_id:'sid'});
      if(url==='/hosted/list') return response([{hosted_id:'host-1',session_id:'sid',status:'running'}]);
      if(url==='/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',selected_model:null,
        tokens:{},tool_uses:{},user_msgs:0,assistant_msgs:0,subagents:[],tasks:[]});
      if(url.startsWith('/sessions/sid/messages')) return response({size:1,messages:[]});
      throw Error('unexpected fetch ' + url);
    });
    b.context.setTimeout = callback => { callback(); return 1; };
    b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
    b.run('updateModelOptions("new:/project", [{name:"团队 Sonnet",model:"vendor-model"}]); bindModel("new:/project", null)');
    b.node('modelsel').value='profile:0';
    b.node('modelsel').onchange();
    b.node('msgbox').value='hello';
    if(useHost) b.node('hostcb').checked=true;
    await b.node('sendbtn').onclick();
    for(let i=0;i<30;i++) await Promise.resolve();
    assert.equal(b.run('view.session'),'sid');
    assert.equal(ccRequests,2);
    assert.equal(b.node('modelsel').value,'profile:0');
    assert.equal(b.node('modelsel').options.find(option=>option.value==='profile:0')?.textContent,'团队 Sonnet');
    assert.equal(b.node('modelcustom').hidden,true);
    const target=useHost?'/hosted':'/new';
    const expected=useHost
      ? {cwd:'/project',text:'hello',profile:null,model:'vendor-model',approval:'full',effort:'default'}
      : {cwd:'/project',text:'hello',profile:null,model:'vendor-model'};
    assert.deepEqual(sent,[[target,expected]]);
    oldOptionsResolve(response({model_options:[{name:'团队 Sonnet',model:'vendor-model'}]}));
    for(let i=0;i<5;i++) await Promise.resolve();
    assert.equal(b.node('modelsel').value,'profile:0');
  }
});

test('同一会话旧 cwd 的慢响应不能覆盖新 cwd 的模型选项', async () => {
  const requests=[];
  const b=boot(url=>new Promise(resolve=>requests.push({url,resolve})));
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", null);');
  const oldRequest=b.run('loadModelOptions("sid", "/old-project")');
  const newRequest=b.run('loadModelOptions("sid", "/new-project")');
  requests[1].resolve(response({model_options:[{name:'New profile',model:'new-model'}]}));
  await newRequest;
  requests[0].resolve(response({model_options:[{name:'Old profile',model:'old-model'}]}));
  await oldRequest;
  assert.deepEqual(requests.map(item=>item.url), [
    '/cc-switch?cwd=%2Fold-project', '/cc-switch?cwd=%2Fnew-project',
  ]);
  assert.deepEqual(b.node('modelsel').options.map(option=>[option.textContent,option.value,option.dataset.kind,option.dataset.model]), [
    ['默认（清除 Web 覆盖）','default','default',undefined],
    ['New profile','profile:0','profile','new-model'], ['自定义 ID','custom','custom',undefined],
  ]);
});

test('异步 profile options 将未改动的已保存模型恢复为 profile label', async () => {
  let finish;
  const b=boot(url=>new Promise(resolve=>finish=resolve));
  b.node('modelsel').options.push(
    {value:'default',dataset:{kind:'default'}}, {value:'custom',dataset:{kind:'custom'}},
  );
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", "vendor-model"); bindModel("sid", "vendor-model")');
  assert.equal(b.node('modelsel').value,'custom');
  const pending=b.run('loadModelOptions("sid", "/project")');
  finish(response({model_options:[{name:'团队 Profile',model:'vendor-model'}]}));
  await pending;
  assert.equal(b.node('modelsel').value,'profile:0');
  assert.equal(b.node('modelsel').options.find(option=>option.value==='profile:0')?.textContent,'团队 Profile');
  assert.equal(b.node('modelcustom').hidden,true);
  assert.equal(b.run('modelDraft("sid").value'),'vendor-model');
});

test('等待 options 时用户输入的自定义模型草稿不被匹配 profile 覆盖', async () => {
  let finish;
  const b=boot(url=>new Promise(resolve=>finish=resolve));
  b.node('modelsel').options.push(
    {value:'default',dataset:{kind:'default'}}, {value:'custom',dataset:{kind:'custom'}},
  );
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", "vendor-model"); bindModel("sid", "vendor-model")');
  b.node('modelcustom').value='user-custom-model';
  b.node('modelcustom').oninput();
  const pending=b.run('loadModelOptions("sid", "/project")');
  finish(response({model_options:[{name:'团队 Profile',model:'vendor-model'}]}));
  await pending;
  assert.equal(b.node('modelsel').value,'custom');
  assert.equal(b.node('modelcustom').value,'user-custom-model');
  assert.equal(b.run('modelDraft("sid").value'),'user-custom-model');
});

test('模型 option 处理兼容没有 find 方法的浏览器 options collection', () => {
  const b=boot(async()=>response({}));
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); updateModelOptions("sid", [{name:"团队 Profile",model:"vendor-model"}]); bindModel("sid", null)');
  const select=b.node('modelsel');
  const items=select.options;
  const options={length:items.length};
  items.forEach((option,index)=>{options[index]=option;});
  select.options=options;
  select.value='profile:0';
  assert.doesNotThrow(()=>select.onchange());
  assert.equal(b.run('modelDraft("sid").value'),'vendor-model');
});

test('异步 profile 响应保留正在编辑的模型 ID 与消息草稿', async () => {
  let finish, requested;
  const b=boot(url=>{requested=url; return new Promise(resolve=>finish=resolve);});
  b.run('curPanel={type:"conv",key:"sid"}; modelDraft("sid", null);');
  b.run('document.getElementById("main").innerHTML=""');
  b.node('modelsel').options.push(
    {value:'default',dataset:{kind:'default'}}, {value:'custom',dataset:{kind:'custom'}},
  );
  b.node('modelsel').value='custom';
  b.node('modelcustom').value='draft-model';
  b.run('bindModel("sid", null)');
  b.node('modelsel').value='custom';
  b.node('modelcustom').value='draft-model';
  b.node('modelcustom').oninput();
  b.node('msgbox').value='message draft';
  const pending=b.run('loadModelOptions("sid", "/project")');
  finish(response({model_options:[{name:'团队 Sonnet',model:'vendor-sonnet'}]}));
  await pending;
  assert.equal(requested,'/cc-switch?cwd=%2Fproject');
  assert.equal(b.node('modelsel').value,'custom');
  assert.equal(b.node('modelcustom').value,'draft-model');
  assert.equal(b.run('modelDraft("sid").value'),'draft-model');
  assert.equal(b.node('msgbox').value,'message draft');
});

test('模型草稿按面板隔离，刷新不覆盖自定义编辑', () => {
  const b = boot();
  b.run('modelDraft("a", "opus"); modelDraft("b", "haiku"); modelDraft("new:/p", null);');
  b.run('modelDrafts.a.value = "custom-id";');
  assert.equal(b.run('modelDraft("a", "sonnet").value'), 'custom-id');
  assert.equal(b.run('modelDraft("b").value'), 'haiku');
  assert.equal(b.run('modelDraft("new:/p").value'), null);
});
test('模型保存响应不能修改其他面板 DOM，null 原样提交', async () => {
  let finish; const requests=[];
  const b=boot((url, opts)=>{requests.push([url, JSON.parse(opts.body)]); return new Promise(r=>finish=r);});
  b.run('curPanel={type:"conv", key:"a"}; modelDraft("a", "opus"); modelDrafts.a.value=null;');
  const pending=b.run('saveModel("a")');
  await Promise.resolve();
  b.run('curPanel={type:"conv", key:"b"}');
  b.node('modelst').textContent='B 状态';
  finish(response({selected_model:null})); await pending;
  assert.deepEqual(requests[0], ['/sessions/a/model', {model:null}]);
  assert.equal(b.node('modelst').textContent, 'B 状态');
});
test('连续模型保存串行发送，最后选择胜出', async () => {
  const pending=[]; const values=[];
  const b=boot((u,o)=>{values.push(JSON.parse(o.body).model); return new Promise(r=>pending.push(r));});
  b.run('modelDraft("a", null).value="opus"');
  const first=b.run('saveModel("a")');
  b.run('modelDrafts.a.value="haiku"; saveModel("a")');
  assert.deepEqual(values,['opus']);
  pending.shift()(response({selected_model:'opus'}));
  for(let i=0;i<8;i++) await Promise.resolve();
  assert.deepEqual(values,['opus','haiku']);
  pending.shift()(response({selected_model:'haiku'})); await first;
  assert.equal(b.run('modelDrafts.a.value'),'haiku');
});
test('cc-switch 应用确认包含整文件覆盖、共享及不重启边界，只发送契约字段', async () => {
  const requests=[]; let warning='';
  const b=boot(async(u,o)=>{requests.push([u,JSON.parse(o.body)]); return response({initialized:true,available:true,
    profiles:['prod'],current_profile:'prod',target_cwd:'/wt',target_path:'/wt/.claude/settings.local.json',revision:'r2',backed_up:true,retained:['CUSTOM_KEY']});});
  b.context.window.confirm=text=>(warning=text,true);
  b.run('curPanel={type:"conv",key:"a"}; ccStates["/wt"]={data:{initialized:true,available:true,profiles:["prod"],current_profile:"prod",target_cwd:"/wt",target_path:"/wt/.claude/settings.local.json",revision:"r1"}, profile:"prod"};');
  await b.run('applyCc("/wt")');
  assert.match(warning,/整文件覆盖/); assert.match(warning,/备份/); assert.match(warning,/同目录/);
  assert.match(warning,/不.*重启/); assert.match(warning,/\/wt\/\.claude\/settings.local.json/);
  assert.deepEqual(requests[0],['/cc-switch/local',{cwd:'/wt',profile:'prod',confirm:true,revision:'r1'}]);
  assert.match(b.run('ccStates["/wt"].message'),/重新托管/);
  assert.match(b.run('ccStates["/wt"].message'),/保留了用户修改的字段：CUSTOM_KEY/);
});
test('不可用 cc-switch 不执行写入，目标 pending 不互相阻塞', async () => {
  const b=boot();
  b.run('ccStates["/a"]={data:{initialized:false,available:false},profile:"x"}; ccStates["/b"]={pending:true};');
  await b.run('applyCc("/a")');
  assert.equal(b.run('ccStates["/b"].pending'), true);
});
test('审批卡片与富工具结果渲染，中断按钮随托管状态启用', () => {
  const b=boot();
  const card=b.run('interactionHtml({id:"r1",tool_name:"Bash",preview:{kind:"text",text:"ls -la"},' +
    'allow_always:true,reason:"runs a command",state:"pending"})');
  assert.match(card,/需要审批/); assert.match(card,/始终允许/); assert.match(card,/ls -la/);
  const result=b.run('convHtml([{role:"assistant",ts:0,parts:[{type:"tool",name:"Edit",' +
    'input:"{}",result:{kind:"diff",text:"-old"+String.fromCharCode(10)+"+new"}}]}])');
  assert.match(result,/diff-del/); assert.match(result,/diff-add/);
  const standalone=b.run('convHtml([{role:"tool",ts:0,parts:[{type:"tool_result",' +
    'kind:"text",text:"tool output",is_error:false}]}])');
  assert.match(standalone,/tool output/);
  b.run('updateHostedControls({hosted:true,hosted_busy:false,hosted_queued:2,approval:"full"})');
  assert.equal(b.node('intbtn').disabled,true);
  assert.equal(b.node('approvalsel').value,'full');
  b.run('updateHostedControls({hosted:true,hosted_busy:true,approval:"ask"})');
  assert.equal(b.node('intbtn').disabled,false);
});
test('全局待审批计数显示且零时入口保留', () => {
  const b=boot();
  b.run('sessions=[{id:"a",pending_interactions:1},{id:"b",pending_interactions:2}]');
  b.run('renderPendingBadge()');
  assert.equal(b.node('pendingbadge').textContent,'待审批 3');
  assert.equal(b.node('pendingbadge').style.display,'inline-block');
  b.run('sessions=[{id:"a",pending_interactions:0}]');
  b.run('renderPendingBadge()');
  assert.equal(b.node('pendingbadge').style.display,'inline-block');
});
test('全局托管计数显示、隐藏与点击进列表', () => {
  const b=boot();
  b.run('sessions=[{id:"a",hosted:true},{id:"b",hosted:false},{id:"c",hosted:true}]');
  b.run('renderHostedBadge()');
  assert.equal(b.node('hostedbadge').textContent,'托管 2');
  assert.equal(b.node('hostedbadge').style.display,'inline-block');
  b.run('sessions=[{id:"a",hosted:false}]');
  b.run('renderHostedBadge()');
  assert.equal(b.node('hostedbadge').style.display,'none');
  // 点击进入托管列表页，不直接跳会话
  b.run('sessions=[{id:"a",project:"/p",hosted:false},{id:"b",project:"/p",hosted:true}]');
  b.node('hostedbadge').click();
  assert.deepEqual({...b.run('view')}, {hosted:true,project:null,session:null,new:false});
});
test('项目侧栏按名称固定排序，首次进入仍选中最近活跃项目', () => {
  const b=boot();
  const pairs = [
    {id:'1',cwd:'/b/project-b',project:'/b/project-b',state:'idle',last_event_at:900},
    {id:'2',cwd:'/a/project-a',project:'/a/project-a',state:'working',last_event_at:100},
  ];
  b.run(`sessions=${JSON.stringify(pairs)}`);
  assert.equal(b.run('groupByProject().map(p=>p.cwd).join(",")'), '/a/project-a,/b/project-b');
  assert.equal(b.run('view={project:null,session:null,new:false}; renderMain(); view.project'), '/b/project-b');
  // 活跃时间变化不再影响侧栏顺序
  b.run('sessions[1].last_event_at=9999');
  assert.equal(b.run('groupByProject().map(p=>p.cwd).join(",")'), '/a/project-a,/b/project-b');
});
test('项目星标：本地先置顶，服务端确认后保持，失败回滚', async () => {
  const posts = [];
  let fail = false, revision = 0;
  const b=boot(async (url, opts={}) => {
    if(url === '/projects/starred' && opts.method === 'POST'){
      const body = JSON.parse(opts.body);
      posts.push(body);
      if(fail) return {ok:false, status:500, json:async()=>({error:'disk'})};
      revision += 1;
      return response({cwd:body.cwd, starred:body.starred, revision,
        starred_projects:body.starred ? [body.cwd] : []});
    }
    return response([]);
  });
  b.run(`sessions=[
    {id:'1',cwd:'/b/project-b',project:'/b/project-b',state:'idle',last_event_at:9},
    {id:'2',cwd:'/a/project-a',project:'/a/project-a',state:'idle',last_event_at:8}];
    starredProjects=new Set(); starredConfirmed=new Set(); starredRevision=-1;
    view={project:null,session:null,new:false}; renderMain();`);
  assert.equal(b.run('groupByProject().map(p=>p.cwd).join(",")'), '/a/project-a,/b/project-b');
  assert.match(b.node('projs').innerHTML, /starbtn/);
  // 侧栏事件委托：点星标只切换星标，不进入项目
  b.run(`document.getElementById("projs").listeners.click[0]({target:{
    closest: sel => sel === ".starbtn" ? {dataset:{cwd:"/b/project-b"}} : null
  }, preventDefault(){}, stopPropagation(){}})`);
  assert.equal(b.run('groupByProject().map(p=>p.cwd).join(",")'), '/b/project-b,/a/project-a');
  await new Promise(r => setTimeout(r, 0));
  assert.deepEqual(posts, [{cwd:'/b/project-b', starred:true}]);
  assert.equal(b.run('groupByProject()[0].starred'), true);
  assert.match(b.node('projs').innerHTML, /starbtn on/);

  b.run('toggleProjectStar("/b/project-b")');
  await new Promise(r => setTimeout(r, 0));
  assert.deepEqual(posts[1], {cwd:'/b/project-b', starred:false});
  assert.equal(b.run('groupByProject().map(p=>p.cwd).join(",")'), '/a/project-a,/b/project-b');

  fail = true;
  b.run('toggleProjectStar("/a/project-a")');
  assert.equal(b.run('starredProjects.has("/a/project-a")'), true);
  await new Promise(r => setTimeout(r, 0));
  assert.equal(b.run('starredProjects.has("/a/project-a")'), false);
  assert.match(b.node('err').textContent, /星标保存失败/);

  // 其他标签页的星标变更经 SSE 到达后直接重排
  b.run('onGlobalSse({data: JSON.stringify({type:"projects_starred_changed",seq:99,session:null,' +
    'data:{starred:["/b/project-b"],revision:5}})});');
  assert.equal(b.run('groupByProject().map(p=>p.cwd).join(",")'), '/b/project-b,/a/project-a');
});
test('项目星标：连续失败回滚到服务端确认状态，而不是逆操作', async () => {
  const b=boot(async (url, opts={}) => {
    if(url === '/projects/starred' && opts.method === 'POST')
      return {ok:false, status:500, json:async()=>({error:'disk'})};
    return response([]);
  });
  b.run(`sessions=[{id:'1',cwd:'/p',project:'/p',state:'idle',last_event_at:1}];
    starredProjects=new Set(); starredConfirmed=new Set(); starredRevision=-1;
    view={project:'/p',session:null,new:false}; renderMain();`);
  // 第一次星标与随后的取消都在请求返回前排队，且两次都失败
  b.run('toggleProjectStar("/p")');
  assert.equal(b.run('starredProjects.has("/p")'), true);
  b.run('toggleProjectStar("/p")');
  assert.equal(b.run('starredProjects.has("/p")'), false);
  await new Promise(r => setTimeout(r, 0));
  // 服务端从未写入；旧实现会在第二次失败时“回滚”成已星标
  assert.equal(b.run('starredProjects.has("/p")'), false);
  assert.equal(b.run('starredConfirmed.has("/p")'), false);
  assert.equal(b.run('groupByProject().some(p=>p.starred)'), false);
  assert.match(b.node('err').textContent, /星标保存失败/);
});
test('项目星标：旧 revision 的事件与启动 GET 不回退已应用的新状态', async () => {
  const b=boot(async url => {
    if(url === '/projects/starred') return response({starred:['/a/project-a'], revision:4});
    return response([]);
  });
  b.run(`sessions=[
    {id:'1',cwd:'/a/project-a',project:'/a/project-a',state:'idle',last_event_at:1},
    {id:'2',cwd:'/b/project-b',project:'/b/project-b',state:'idle',last_event_at:2}];
    starredProjects=new Set(); starredConfirmed=new Set(); starredRevision=-1;
    view={project:'/a/project-a',session:null,new:false}; renderMain();`);
  b.run('onGlobalSse({data: JSON.stringify({type:"projects_starred_changed",seq:10,session:null,' +
    'data:{starred:["/b/project-b"],revision:5}})});');
  assert.equal(b.run('groupByProject()[0].cwd'), '/b/project-b');
  // 乱序到达的旧事件被丢弃
  b.run('onGlobalSse({data: JSON.stringify({type:"projects_starred_changed",seq:11,session:null,' +
    'data:{starred:["/a/project-a"],revision:4}})});');
  assert.equal(b.run('groupByProject()[0].cwd'), '/b/project-b');
  // 启动 GET 返回更旧的 revision 时同样不能回退
  await b.run('loadStarredProjects()');
  assert.equal(b.run('starredRevision'), 5);
  assert.equal(b.run('groupByProject()[0].cwd'), '/b/project-b');
});
test('项目星标：变更加载只重排侧栏，不触发会话消息重新拉取', async () => {
  const requests = [];
  const b=boot(async (url, opts={}) => {
    requests.push([url, opts.method || 'GET']);
    if(url === '/projects/starred' && opts.method === 'POST')
      return response({cwd:'/p', starred:true, starred_projects:['/p'], revision:1});
    return response([]);
  });
  b.run(`sessions=[{id:'a',cwd:'/p',project:'/p',state:'idle',last_event_at:1}];
    starredProjects=new Set(); starredConfirmed=new Set(); starredRevision=-1;
    view={project:'/p',session:'a',new:false}; curPanel={type:'conv',key:'a'};
    convState={id:'a',msgs:[],start:0,cursor:0,total:0,size:0};`);
  b.run('toggleProjectStar("/p")');
  await new Promise(r => setTimeout(r, 0));
  assert.deepEqual(requests, [['/projects/starred','POST']]);
});
test('SSE 快照更新会话列表与流式文本状态', async () => {
  const b=boot();
  b.run(`view={project:"/p",session:null,new:false}; onGlobalSse({data: JSON.stringify(
    {type:"snapshot",seq:1,session:null,
     data:{sessions:[{id:"s1",project:"/p",cwd:"/p",state:"idle",
       last_event_at:1,last_input_at:1}],interactions:[]}})});`);
  assert.equal(b.run('sessions.length'),1);
  assert.equal(b.run('globalSeq'),1);
  b.run('view={project:"/p",session:"s1",new:false}; ' +
    'onGlobalSse({data: JSON.stringify({type:"turn_delta",seq:2,session:"s1",' +
    'data:{text:"你好"}})});');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(b.run('liveText'),'你好');
  b.run('onGlobalSse({data: JSON.stringify({type:"turn_finished",seq:3,session:"s1",data:{}})});');
  assert.equal(b.run('liveText'),'');
});
test('对话分页状态渲染与加载更早按钮', () => {
  const b=boot();
  b.run('convState={id:"s1",msgs:[' +
    '{role:"user",ts:0,parts:[{type:"text",text:"old"}]},' +
    '{role:"assistant",ts:1,parts:[{type:"text",text:"new"}]}],' +
    'total:10,start:8,size:1,hasMore:true,loadingEarlier:false}; renderConvList();');
  const html=b.node('conv').innerHTML;
  assert.match(html,/old/); assert.match(html,/new/); assert.match(html,/loadearlier/);
  assert.equal(b.node('convcount').textContent,'对话 (2/10)');
  b.run('convState.hasMore=false; renderConvList();');
  assert.doesNotMatch(b.node('conv').innerHTML,/loadearlier/);
});
test('跨块分页吸收已合并的工具结果与备注', () => {
  const b=boot();
  const merged=b.run(`mergeEarlierMessages(
    [{role:'assistant',parts:[{type:'tool',tool_use_id:'t1',name:'Bash',
      result:{type:'tool_result',tool_use_id:'t1',text:'ok'},notes:['note']}]},
     {role:'user',parts:[{type:'text',text:'older'}]}],
    [{role:'tool',parts:[{type:'tool_result',tool_use_id:'t1',text:'ok'},
      {type:'tool_note',tool_use_id:'t1',text:'note'},{type:'text',text:'keep'}]}])`);
  assert.equal(merged.length,3);
  // 新加载块的孤儿结果/备注被吸收，仅保留普通文本
  assert.equal(merged[2].parts.length,1);
  assert.equal(merged[2].parts[0].text,'keep');
  // 已合并的工具卡不重复追加结果与备注
  assert.equal(merged[0].parts[0].result.text,'ok');
  assert.equal(JSON.stringify(merged[0].parts[0].notes),'["note"]');
});
function useConvDom(b){
  const conv=b.node('conv'), children=[];
  Object.defineProperty(conv,'firstChild',{get:()=>children[0]||null});
  conv.querySelectorAll=()=>[...children];
  conv.insertBefore=(node,anchor)=>{
    const i=anchor?children.indexOf(anchor):children.length;
    children.splice(i<0?children.length:i,0,node); return node;};
  b.context.document.createElement=()=>{
    const node={dataset:{},removed:false,
      remove(){this.removed=true;const i=children.indexOf(this);if(i>=0)children.splice(i,1);},
      querySelector(){return null;},querySelectorAll(){return [];}};
    Object.defineProperty(node,'nextSibling',{get(){return children[children.indexOf(this)+1]||null;}});
    const tpl={};
    Object.defineProperty(tpl,'innerHTML',{set(v){node.innerHTML=v;}});
    Object.defineProperty(tpl,'content',{value:{firstElementChild:node}});
    return tpl;};
  return children;
}

test('密钥只读导航不会复用同 SID 普通页的裸工具全文链接', async () => {
  const b=boot(async url=>{
    const u=new URL(url,'http://unit'), project=u.searchParams.get('project');
    const data={id:'a',project:'/p',report_readonly:project!==null};
    if(u.pathname.endsWith('/messages')) return response({...data, start:0,end:1,total:1,size:10,has_more:false,
      messages:[{role:'assistant',ts:1,parts:[{type:'tool',name:'Bash',tool_use_id:'t',result:{kind:'text',text:'t',full_ref:'r'}}]}]});
    if(u.pathname==='/sessions/a') return response({...data,title:'A',state:'idle',cwd:'/p',tokens:{}});
    return response([]);
  });
  const children=useConvDom(b);
  b.run('navigate({project:"/p",session:"a"})'); await flush();
  const first=children[0];
  assert.match(first.innerHTML,/tool-result\?ref=r"/);
  b.run('navigate({project:"/p",session:"a",secretCheck:true})'); await flush();
  assert.notEqual(children[0],first);
  assert.match(children[0].innerHTML,/tool-result\?ref=r&amp;project=%2Fp/);
  b.run('renderConvList()');
  const scoped=children[0];
  b.run('navigate({project:"/p",session:"a"})'); await flush();
  assert.notEqual(children[0],scoped);
  assert.match(children[0].innerHTML,/tool-result\?ref=r"/);
});

test('renderConvList 按分组复用 DOM 节点，markdown 只处理新增组', () => {
  const b=boot(), children=useConvDom(b);
  b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; '+
    'convState={id:"a",msgs:[' +
    '{role:"user",ts:1,parts:[{type:"text",text:"q1"}]},' +
    '{role:"assistant",ts:2,parts:[{type:"text",text:"a1"}]},' +
    '{role:"user",ts:3,parts:[{type:"text",text:"q2"}]}],total:3,start:0,hasMore:false,loadingEarlier:false}; '+
    'const __md=md; let mdCalls=0; md=t=>{mdCalls++; return __md(t);}; renderConvList();');
  assert.equal(children.length,3);
  const before=[...children];
  const mdAfterFirst=b.run('mdCalls');
  b.run('convState.msgs.push({role:"assistant",ts:4,parts:[{type:"text",text:"a2"}]}); convState.total=4; renderConvList();');
  assert.equal(children.length,4);
  assert.equal(children[0],before[0],'未变化组复用原节点');
  assert.equal(children[1],before[1]);
  assert.equal(children[2],before[2]);
  assert.equal(b.run('mdCalls')-mdAfterFirst,1,'markdown 只处理新增的助手组');
});
test('renderConvList 前插历史与同角色扩张只重建边界组', () => {
  const b=boot(), children=useConvDom(b);
  b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; '+
    'convState={id:"a",msgs:[' +
    '{role:"user",ts:1,parts:[{type:"text",text:"q1"}]},' +
    '{role:"assistant",ts:2,parts:[{type:"text",text:"a1"}]}],total:2,start:0,hasMore:false,loadingEarlier:false}; '+
    'renderConvList();');
  assert.equal(children.length,2);
  const q1=children[0], a1=children[1];
  // 前插一个不同角色的组：新组在前，原有两个组节点原样保留
  b.run('convState.msgs.unshift({role:"system",ts:0,parts:[{type:"text",text:"sys0"}]}); convState.total=3; renderConvList();');
  assert.equal(children.length,3);
  assert.equal(children[1],q1,'原用户组节点复用');
  assert.equal(children[2],a1,'原助手组节点复用');
  // 末尾追加同角色消息：只有助手组重建，前面的组不动
  const sys0=children[0];
  b.run('convState.msgs.push({role:"assistant",ts:3,parts:[{type:"text",text:"a2"}]}); convState.total=4; renderConvList();');
  assert.equal(children.length,3);
  assert.equal(children[0],sys0);
  assert.equal(children[1],q1);
  assert.notEqual(children[2],a1,'同角色扩张的边界组重建');
});
test('计划与选择卡片渲染及答案收集', () => {
  const b=boot();
  const plan=b.run('interactionHtml({id:"p1",kind:"plan",state:"pending",' +
    'preview:{kind:"text",text:"# Plan"}})');
  assert.match(plan,/批准计划/); assert.match(plan,/继续规划/);
  assert.match(plan,/keep planning/);
  const choice=b.run('interactionHtml({id:"c1",kind:"choice",state:"pending",questions:[' +
    '{question:"Q1",header:"URL 方案",multiSelect:true,' +
    'options:[{label:"A",description:"说明 A"},{label:"B",preview:"code B"}]}]})');
  assert.match(choice,/checkbox/); assert.match(choice,/Q1/);
  assert.match(choice,/URL 方案/); assert.match(choice,/说明 A/);
  assert.match(choice,/choice-opt/); assert.match(choice,/data-act="choice-submit"/);
  // 问题列表单独包一层滚动容器，卡片高度不随问题数量无限增长
  assert.match(choice,/<div class="choice-list">/);
  // 选项 preview 渲染为等宽块；提交按钮初始禁用；跳过带明确拒绝语义
  assert.match(choice,/opt-preview/); assert.match(choice,/code B/);
  assert.match(choice,/choice-submit" disabled/);
  assert.match(choice,/declined to answer; continue in the conversation/);
  // 作答按序号提交：显示文本（含打码占位）不能当答案
  const indexed=b.run('interactionHtml({id:"c2",kind:"choice",state:"pending",answers_indexed:true,' +
    'questions:[{question:"<redacted-token>",options:[{label:"<redacted-token>"},{label:"B"}]}]})');
  assert.match(indexed,/data-option="0".*data-option="1"/s);
  assert.doesNotMatch(indexed,/data-label=|data-q=/);
  const free=b.run('collectChoiceAnswers({querySelectorAll:()=>[' +
    '{querySelector:()=>({value:"custom"}),querySelectorAll:()=>[]}]})');
  assert.equal(JSON.stringify(free), JSON.stringify([{free:'custom'}]));
  const picked=b.run('collectChoiceAnswers({querySelectorAll:()=>[' +
    '{querySelector:()=>null,' +
    'querySelectorAll:()=>[{dataset:{option:"0"}},{dataset:{option:"1"}}]}]})');
  assert.equal(JSON.stringify(picked), JSON.stringify([{options:[0,1]}]));
});
test('交互卡片按卡片级 diff 保留作答中的 DOM，提交按钮随作答启停', () => {
  const b=boot();
  // 给 interactions 容器与 template 装最小 DOM shim
  const el=b.node('interactions');
  const children=[];
  Object.defineProperty(el,'firstChild',{get:()=>children[0]||null});
  el.querySelectorAll=()=>[...children];
  el.insertBefore=(card,anchor)=>{
    const i=anchor?children.indexOf(anchor):children.length;
    children.splice(i<0?children.length:i,0,card); return card;};
  let seq=0;
  b.context.document.createElement=()=>{
    const card={dataset:{sig:'sig-'+(++seq)},removed:false,
      remove(){this.removed=true;const i=children.indexOf(this);if(i>=0)children.splice(i,1);},
      querySelector(){return null;},querySelectorAll(){return [];}};
    Object.defineProperty(card,'nextSibling',{get(){return children[children.indexOf(this)+1]||null;}});
    const tpl={};
    // data-sig 是 diff 的键，从 interactionHtml 生成的 HTML 里解析回卡片
    Object.defineProperty(tpl,'innerHTML',{set(v){
      const m=v.match(/data-sig="([^"]*)"/); if(m) card.dataset.sig=m[1];}});
    Object.defineProperty(tpl,'content',{value:{firstElementChild:card}});
    return tpl;};
  const choiceA={id:'a',state:'pending',kind:'choice',questions:[]};
  const permB={id:'b',state:'pending',tool_name:'Bash',preview:{kind:'text',text:'ls'}};
  const permC={id:'c',state:'pending',tool_name:'Bash',preview:{kind:'text',text:'pwd'}};
  b.run(`renderInteractions([${JSON.stringify(choiceA)},${JSON.stringify(permB)}])`);
  assert.equal(children.length,2);
  const cardA=children[0];
  // 其他交互解决/新增：作答中的 choice 卡 DOM 原样保留，勾选和输入不丢失
  b.run(`renderInteractions([${JSON.stringify(choiceA)},${JSON.stringify(permC)}])`);
  assert.equal(children[0],cardA);
  assert.equal(children.length,2);
  // 自身状态变化（解决）才重建
  b.run(`renderInteractions([${JSON.stringify({...choiceA,state:'allowed'})}])`);
  assert.notEqual(children[0],cardA);
  b.run('renderInteractions([])');
  assert.equal(children.length,0);
  // refreshChoiceSubmit：每题都有答案（自由文本或勾选）才启用提交
  const disabled=b.run('(function(){const btn={disabled:true,title:"t"};' +
    'const mkq=(free,checked)=>({querySelector:s=>s===".choice-free"?{value:free}:' +
    '(s==="input:checked"?(checked[0]||null):null),' +
    'querySelectorAll:s=>checked});' +
    'const card={querySelector:s=>btn,querySelectorAll:s=>[mkq("hi",[]),mkq("",[])]};' +
    'refreshChoiceSubmit(card);return btn.disabled;})()');
  assert.equal(disabled,true);
  const enabled=b.run('(function(){const btn={disabled:true,title:"t"};' +
    'const mkq=(free,checked)=>({querySelector:s=>s===".choice-free"?{value:free}:' +
    '(s==="input:checked"?(checked[0]||null):null),' +
    'querySelectorAll:s=>checked});' +
    'const card={querySelector:s=>btn,querySelectorAll:s=>[mkq("hi",[]),mkq("",[{dataset:{label:"A"}}])]};' +
    'refreshChoiceSubmit(card);return btn.disabled;})()');
  assert.equal(enabled,false);
});
test('SSE 事件触发的列表刷新遵循用户设置的间隔', async () => {
  const requested = [];
  const b = boot(async url => { requested.push(url); return response([]); });
  const timers = [];
  b.context.setTimeout = (fn, ms) => { timers.push({fn, ms}); return timers.length; };
  b.context.clearTimeout = id => { if(id && timers[id - 1]) timers[id - 1].cancelled = true; };
  b.node('ival').value = '5000';
  await b.run('load()');                    // 页面首屏加载 /sessions
  assert.deepEqual(requested, ['/sessions']);
  timers.length = 0;
  b.run('scheduleListRefresh()');           // 紧接着到达一条 SSE 事件
  assert.equal(timers.length, 1);
  assert.ok(timers[0].ms >= 4900,
    `用户间隔 5s 时事件不应立刻刷新列表，实际排定 ${timers[0].ms}ms`);
});
test('API 重试横幅显示错误与重试次数，清除后隐藏', () => {
  const b=boot();
  const el=b.node('apierr');
  b.run('renderApiError({text:"503 model temporarily unavailable",ts:Date.now()/1000,' +
    'retry_attempt:3,max_retries:10,retry_in_ms:3000})');
  assert.match(el.textContent, /503 model temporarily unavailable/);
  assert.match(el.textContent, /3\/10/);
  assert.match(el.textContent, /3 秒后/);
  assert.notEqual(el.style.display, 'none');
  b.run('renderApiError(null)');
  assert.equal(el.textContent, '');
  assert.equal(el.style.display, 'none');
});
test('URL 路由使用可读路径，并能解析旧编码链接', () => {
  const b = boot();
  const cwd = 'F:\\code\\proj one';
  b.context.v = {project: cwd, session: null, new: false};
  assert.equal(b.run('routePath(v)'), '/p/F:/code/proj%20one');
  b.context.v = {project: cwd, session: '0f3c-uuid', new: false};
  assert.equal(b.run('routePath(v)'), '/p/F:/code/proj%20one/s/0f3c-uuid');
  b.context.v = {project: cwd, session: null, new: true};
  assert.equal(b.run('routePath(v)'), '/p/F:/code/proj%20one/new');
  b.context.v = {project: null, session: null, new: false};
  assert.equal(b.run('routePath(v)'), '/');
  // POSIX 绝对路径不应出现 /p//home/... 这样的双斜杠
  b.context.v = {project: '/home/me/proj', session: null, new: false};
  assert.equal(b.run('routePath(v)'), '/p/home/me/proj');

  b.context.path = '/p/F:/code/proj%20one/s/abc';
  assert.deepEqual({...b.run('parseRoute(path)')},
    {project: 'F:/code/proj one', session: 'abc', new: false,
     fullProject: 'F:/code/proj one/s/abc'});
  b.context.path = '/p/F:/code/proj%20one';
  assert.deepEqual({...b.run('parseRoute(path)')},
    {project: 'F:/code/proj one', session: null, new: false,
     fullProject: 'F:/code/proj one'});
  b.context.path = '/p/F:/code/proj%20one/new';
  assert.deepEqual({...b.run('parseRoute(path)')},
    {project: 'F:/code/proj one', session: null, new: true,
     fullProject: 'F:/code/proj one/new'});
  // 旧格式（整条路径一个编码段）仍可解析
  b.context.path = '/p/F%3A%5Ccode%5Cproj%20one/s/abc';
  assert.equal(b.run('parseRoute(path).project'), cwd);

  for(const bad of ['/', '/p/', '/s/abc', '/p/%E0%A4%A']){
    b.context.path = bad;
    assert.equal(b.run('parseRoute(path)'), null, bad);
  }

  // 目录本身叫 new 时优先按项目列表解析
  b.context.__projects = [{cwd: 'F:\\code\\new'}];
  b.context.__route = {project: 'F:/code', session: null, new: true,
                       fullProject: 'F:/code/new'};
  b.run('view = __route; resolveViewProject(__projects)');
  assert.equal(b.run('view.project'), 'F:\\code\\new');
  assert.equal(b.run('view.new'), false);
});
test('导航同步 URL，并在默认项目解析后替换首页地址', () => {
  const b = boot();
  b.context.__s = {id:'s1', project:'F:\\code\\p', cwd:'F:\\code\\p',
                   state:'idle', tokens:{}};
  b.run('sessions = [__s]');

  b.context.__next = {project:'F:\\code\\p', session:null, new:false};
  b.run('navigate(__next)');
  assert.deepEqual(b.historyCalls, [['push', '/p/F:/code/p']]);
  assert.equal(b.location.pathname, '/p/F:/code/p');

  b.context.__next = {project:'F:\\code\\p', session:'s1', new:false};
  b.run('navigate(__next)');
  assert.deepEqual(b.historyCalls[1], ['push', '/p/F:/code/p/s/s1']);
  assert.equal(b.run('view.session'), 's1');

  b.context.__next = {project:'F:\\code\\p', session:null, new:false};
  b.run('navigate(__next)');
  assert.equal(b.historyCalls.length, 3);

  // 回到根路径：数据已加载，应自动选中项目并 replace 成项目地址
  b.location.pathname = '/';
  b.run('navigate({project:null, session:null, new:false})');
  assert.deepEqual(b.historyCalls[3], ['replace', '/p/F:/code/p']);
});

test('子代理折叠区显示运行数与状态圆点', () => {
  const b = boot();
  const html = b.run(`infoHtml({id:"s1", tokens:{}, subagents:[
    {type:"Explore", description:"scan", state:"running"},
    {type:"claude", description:"write", state:"done"},
    {type:"claude", description:"bad", state:"error"},
  ], tasks:[]})`);
  assert.ok(html.includes('1 运行中'));
  assert.ok(html.includes('dot run'));
  assert.ok(html.includes('dot done'));
  assert.ok(html.includes('dot err'));
});

test('会话卡片 chip 显示运行中子代理数', () => {
  const b = boot();
  b.run(`renderSessionList({cwd:"/p", sessions:[
    {id:"s1", state:"idle", subagent_count:3, subagents_running:2},
    {id:"s2", state:"idle", subagent_count:1, subagents_running:0},
  ], out:0})`);
  const html = b.node("sessioncards").innerHTML;
  assert.ok(html.includes('3 子代理 · 2 运行中'));
  assert.ok(html.includes('1 子代理'));
  assert.ok(!html.includes('1 子代理 ·'));   // 无运行中时不追加
});

test('command part 渲染为命令气泡与折叠输出', () => {
  const b = boot();
  const html = b.run(`convHtml([{role:"system", ts:0, parts:[
    {type:"command", command:"/model", args:"deepseek-v4.1-flash"},
    {type:"command_output", text:"switched"},
  ]}])`);
  assert.ok(html.includes('class="cmd"'));
  assert.ok(html.includes('/model'));
  assert.ok(html.includes('deepseek-v4.1-flash'));
  assert.ok(html.includes('命令输出'));
  assert.ok(html.includes('switched'));
});

test('sendJobText 对斜杠命令显示命令文案', () => {
  const b = boot();
  // 命令名本身也可能命中敏感模式：只保留“命令”这一类别
  b.run(`sendJobs["s1"] = {status:"sending", command:true}`);
  assert.equal(b.run(`sendJobText("s1")`), "命令发送中…");
  b.run(`sendJobs["s1"] = {status:"queued", command:true}`);
  assert.equal(b.run(`sendJobText("s1")`), "命令排队中…");
  b.run(`sendJobs["s1"] = {status:"running", command:true}`);
  assert.equal(b.run(`sendJobText("s1")`), "正在执行命令…");
  b.run(`sendJobs["s1"] = {status:"running", command:false}`);
  assert.equal(b.run(`sendJobText("s1")`), "Claude 正在处理…");
});

test('已完成/已取消提示只短暂显示，不长期占据发送区', () => {
  const b = boot();
  b.run('sendJobs["s1"] = {status:"done", finishedAt:Date.now()}');
  assert.equal(b.run(`sendJobText("s1")`), "已完成");
  b.run(`sendJobs["s1"].finishedAt = Date.now() - SEND_DONE_HIDE_MS - 1`);
  assert.equal(b.run(`sendJobText("s1")`), "");
  b.run('sendJobs["s2"] = {status:"cancelled", finishedAt:Date.now()}');
  assert.equal(b.run(`sendJobText("s2")`), "已取消");
  b.run(`sendJobs["s2"].finishedAt = Date.now() - SEND_DONE_HIDE_MS - 1`);
  assert.equal(b.run(`sendJobText("s2")`), "");
  // 失败有行动价值，保持显示
  b.run('sendJobs["s3"] = {status:"failed", error:"boom", finishedAt:1}');
  assert.equal(b.run(`sendJobText("s3")`), "失败");
});

test('202 后保留命令类别，状态文案不中断且不回显原文', async () => {
  // bindSendBox 全流程：POST 返回 202 后重建 sendJobs，若丢 command 字段，
  // 斜杠命令的状态文案会回落成普通"排队中/Claude 正在处理"
  const texts = [];
  let polls = 0;
  const b = boot(async(url)=>{
    if(url==='/sessions/sid/message') return {ok:true,status:202,json:async()=>({job_id:'job-1'})};
    if(url==='/jobs/job-1') return response({status: ++polls === 1 ? 'queued' : 'done'});
    if(url==='/sessions') return response([]);
    throw Error('unexpected fetch ' + url);
  });
  b.context.texts = texts;
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); bindSendBox("sid", {})');
  // 收集每次 updateSendSt 时的状态文案
  b.run('const _oldUpd = updateSendSt; updateSendSt = id => { _oldUpd(id); texts.push(sendJobText(id)); };');
  b.node('msgbox').value='/model x';
  await b.node('sendbtn').onclick();
  assert.ok(texts.includes('命令排队中…') || texts.includes('正在执行命令…'),
    '命令状态文案应出现，实际: ' + JSON.stringify(texts));
  // 反向断言：queued/running 阶段不应回落成裸的普通文案
  assert.ok(!texts.includes('排队中…'), '202 后不应丢失命令前缀，实际: ' + JSON.stringify(texts));
});

test('设备时钟偏差不影响回显对账（不再比较 submittedAt 与转录 ts）', () => {
  const b = boot();
  // 浏览器时钟比转录时间快：真实 user 消息的 ts 早于 submittedAt
  b.run('convState={id:"a",start:0,cursor:2,msgs:[{role:"user",parts:[{type:"text",text:"same"}]},{role:"assistant",parts:[]}],total:2};'
      + 'pendingEcho.a={text:"same",token:1,after:2,submittedAt:10000}; renderConvList()');
  assert.equal(b.run('pendingEcho.a.text'),'same');
  b.run('convState.msgs.push({role:"user",ts:9500,parts:[{type:"text",text:"same"}]}); convState.total=3; renderConvList()');
  assert.equal(b.run('pendingEcho.a'),undefined,'时钟偏差时也应在真实消息出现后清除回显');
  // 新会话首条（提交前没有历史，noHistory）同样不能因时钟偏差而重复显示
  b.run('convState={id:"b",start:0,cursor:0,total:0,msgs:[]};'
      + 'pendingEcho.b={text:"hi",token:2,after:0,noHistory:true,submittedAt:10000}; renderConvList()');
  b.run('convState.msgs.push({role:"user",ts:9000,parts:[{type:"text",text:"hi"}]}); convState.total=1; renderConvList()');
  assert.equal(b.run('pendingEcho.b'),undefined,'新会话首条也不受时钟偏差影响');
});

test('繁忙回合追加超过 20 条消息后回显仍按水位对账', () => {
  // 助手工具调用每步一条消息：两次刷新之间可能追加 20+ 条，
  // 回显不能用“末尾 20 条”窗口把水位处的真实 user 消息挡在外面。
  const b = boot();
  b.run('convState={id:"a",start:0,cursor:1,total:1,msgs:[{role:"assistant",parts:[]}]};'
      + 'pendingEcho.a={text:"follow-up",token:1,after:1,submittedAt:1};');
  b.run('convState.msgs.push({role:"user",ts:2,parts:[{type:"text",text:"follow-up"}]});'
      + 'for(let i=0;i<25;i++) convState.msgs.push({role:"assistant",parts:[]});'
      + 'convState.total=27; convState.cursor=27; renderConvList()');
  assert.equal(b.run('pendingEcho.a'), undefined, '水位消息在末尾窗口之外也要能被对账清除');
  // 新会话首条（after=0、noHistory）同理：它的位置是窗口开头的 0 号消息
  b.run('convState={id:"b",start:0,cursor:0,total:0,msgs:[]};'
      + 'pendingEcho.b={text:"first",token:2,after:0,noHistory:true};');
  b.run('convState.msgs=[{role:"user",ts:2,parts:[{type:"text",text:"first"}]}];'
      + 'for(let i=0;i<25;i++) convState.msgs.push({role:"assistant",parts:[]});'
      + 'convState.total=26; convState.cursor=26; renderConvList()');
  assert.equal(b.run('pendingEcho.b'), undefined, '新会话首条也不能被窗口挤掉');
});

test('echoVisible 按提交身份与水位对账，不比对原文', () => {
  const b = boot();
  // 没有 transcript 消息可对应时回显保留；出现对应角色的新消息后退场
  assert.equal(b.run(`echoVisible([], {token:1, after:0})`), true);
  assert.equal(b.run(`echoVisible([{role:"user", parts:[{type:"text", text:"<redacted-token>"}]}], {token:1, after:0})`), false);
  assert.equal(b.run(`echoVisible([{role:"assistant", parts:[{type:"text", text:"hi"}]}], {token:1, after:0})`), true);
  assert.equal(b.run(`echoVisible(null, {token:1})`), false);
  assert.equal(b.run(`echoVisible([], null)`), false);
  assert.equal(b.run(`echoVisible([], {})`), false);
  assert.equal(b.run(`echoVisible([{role:"system", parts:[{type:"command", command:"<redacted-token>"}]}], {token:1, after:0, command:true})`), false);
  assert.equal(b.run(`echoVisible([{role:"system", parts:[{type:"command", command:"/compact"}]}], {token:1, after:0})`), true);
});

test('发送 202 后 pendingEcho 记录并在完成后清除', async () => {
  // 202 后立即有回显；job 到达非 failed 终态时消息必已落盘，未对账的回显兜底清除
  const echoStates = [];
  const b = boot(async(url) => {
    if(url === "/sessions/sid/message") return {ok:true, status:202, json:async()=>({job_id:"j1"})};
    if(url === "/jobs/j1") return response({status:"done"});
    return response({});
  });
  b.context.echoStates = echoStates;
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); bindSendBox("sid", {});');
  // 每次状态更新时采样回显文本，覆盖 202 后、轮询中的窗口
  b.run('const _oldUpd2 = updateSendSt; updateSendSt = id => { _oldUpd2(id); echoStates.push(!!pendingEcho["sid"]); };');
  b.node("msgbox").value = "hello";
  b.node("sendbtn").click();
  for(let i = 0; i < 30; i++) await Promise.resolve();
  assert.ok(echoStates.includes(true), "202 后应有回显，实际: " + JSON.stringify(echoStates));
  assert.equal(b.run(`pendingEcho["sid"]`), undefined, "job 完成后回显应兜底清除");
});

test('回显：接收后显示服务端打码正文并按任务状态标注，不渲染本机草稿', async () => {
  // 会话运行中追发：命令行已收下消息，但转录要等这一轮处理到它才有 user 行。
  // 这段时间气泡显示服务端口径的正文，状态是排队/处理中，而不是停在“发送中”。
  const raw = 'ghp_SYNTHETIC_TEST_SECRET 继续 <b>加粗</b> & 其它';
  let gate, polls = 0;
  const b = boot(async url => {
    if(url === '/sessions/sid/message') return {ok:true, status:202, json:async()=>({
      job_id:'j1', status:'queued', text:'<redacted-token> 继续 <b>加粗</b> & 其它'})};
    if(url === '/jobs/j1'){ polls++; return new Promise(r => { gate = r; }); }
    return response({});
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('load=()=>{}; view={session:"sid"}; curPanel={type:"conv",key:"sid"};'
        + 'convState={id:"sid",msgs:[],start:0,cursor:0,total:0}; bindSendBox("sid", {})');
  typeDraft(b, raw);
  const sent = b.node('sendbtn').onclick();
  for(let i = 0; i < 40; i++) await Promise.resolve();
  assert.equal(polls, 1, '发送请求已接受，正在跟踪任务');
  let html = b.node('conv').innerHTML;
  assert.match(html, /<div class="ubody">&lt;redacted-token&gt; 继续 &lt;b&gt;加粗&lt;\/b&gt; &amp; 其它<\/div>/,
    '气泡应原样显示服务端打码后的正文（HTML 转义）');
  assert.match(html, /用户 · 排队中/);
  for(const gone of [/SYNTHETIC_TEST_SECRET/, /<b>加粗/, /发送中/, /等待转录确认/])
    assert.doesNotMatch(html, gone, String(gone));
  // 命令行开始处理这条消息、转录行还没到：按处理中展示，正文不变
  b.run('sendJobs.sid.status="running"; renderConvList()');
  html = b.node('conv').innerHTML;
  assert.match(html, /用户 · 处理中/);
  assert.match(html, /&lt;redacted-token&gt; 继续/);
  // 转录出现这条消息（回合中被吸收时是 queued_command 附件行）：回显退场
  b.run('convState.msgs=[{role:"user",ts:2,parts:[{type:"text",text:"<redacted-token> 继续 <b>加粗</b> & 其它"}]}];'
        + 'convState.total=1; convState.cursor=1; renderConvList()');
  assert.equal(b.run('pendingEcho.sid'), undefined);
  assert.match(b.node('conv').innerHTML, /<div class="ubody">&lt;redacted-token&gt; 继续/);
  gate(response({status:'done'})); await sent;
});

test('回显：回包没有正文时仍只显示占位，纯图片消息不显示占位', () => {
  const b = boot();
  b.run('convState={id:"sid",msgs:[],total:0}; sendJobs.sid={token:1,jobId:"j",status:"queued"}');
  b.run('pendingEcho.sid={token:1,jobId:"j",after:0}; renderConvList()');
  assert.match(b.node('conv').innerHTML, /消息已提交，等待转录确认/);
  b.run('pendingEcho.sid={token:2,jobId:"j",after:0,text:""}; renderConvList()');
  assert.match(b.node('conv').innerHTML, /用户 · 排队中/);
  assert.doesNotMatch(b.node('conv').innerHTML, /消息已提交/);
});

test('回显链：追发多条时未落盘的全部显示，已落盘的链头摘掉', () => {
  const b = boot();
  b.run('convState={id:"sid",msgs:[],start:0,cursor:0,total:0};'
      + 'sendJobs.sid={token:2,jobId:"jb",status:"queued"};');
  const chain = 'pendingEcho.sid={token:2,jobId:"jb",after:0,text:"第二条",'
      + 'previous:{token:1,jobId:"ja",after:0,text:"第一条"}};';
  // 前一条还没被命令行处理到：不能因为后发了一条就从对话里消失，按发送顺序排在前面
  b.run(chain + 'renderConvList()');
  let html = b.node('conv').innerHTML;
  assert.ok(html.indexOf('>第一条<') < html.indexOf('>第二条<'), '从旧到新排列');
  assert.equal((html.match(/用户 · 排队中/g) || []).length, 2);
  // 前一条被接收、转录里有了它：只摘掉这一条，后一条继续显示
  b.run('convState.msgs=[{role:"user",ts:1,parts:[{type:"text",text:"第一条"}]}]; convState.total=1; renderConvList()');
  assert.equal(b.run('pendingEcho.sid?.text'), '第二条');
  assert.ok(b.run('pendingEcho.sid?.previous == null'), '已落盘的第一条从链上摘掉');
  html = b.node('conv').innerHTML;
  assert.match(html, /class="msg user"><div class="mhead">用户 · [^<]+(?:<button[^>]*>复制<\/button>)?<\/div><div class="ubody">第一条<\/div>/,
    '第一条只剩转录里的正式气泡');
  assert.equal((html.match(/用户 · 排队中/g) || []).length, 1);
  assert.match(html, /ubody">第二条/);
  b.run('convState.msgs.push({role:"user",ts:2,parts:[{type:"text",text:"第二条"}]}); convState.total=2; renderConvList()');
  assert.equal(b.run('pendingEcho.sid'), undefined);
  // 最新一条失败时标红留在原位，前面还在排队的那条照常显示
  b.run('convState.msgs=[]; convState.total=0;' + chain + 'pendingEcho.sid.failed=true; renderConvList()');
  html = b.node('conv').innerHTML;
  assert.match(html, /用户 · 排队中<\/div><div class="ubody">第一条/);
  assert.match(html, /pending failed"><div class="mhead">用户 · 发送失败/);
});

test('回显链：任务收尾只动自己那条回显，并立即重画', () => {
  const b = boot();
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"};'
      + 'convState={id:"sid",msgs:[],start:0,cursor:0,total:0}; sendJobs.sid={token:2,jobId:"jb",status:"queued"};'
      + 'pendingEcho.sid={token:2,jobId:"jb",after:0,text:"第二条",'
      + 'previous:{token:1,jobId:"ja",after:0,text:"第一条"}}; renderConvList()');
  assert.match(b.node('conv').innerHTML, /ubody">第一条/);
  // 最新一条被取消：它退出，前面还在排队的那条不能跟着消失
  b.run('reconcileJob("sid", {id:"jb", status:"cancelled"})');
  assert.equal(b.run('pendingEcho.sid?.text'), '第一条');
  assert.doesNotMatch(b.node('conv').innerHTML, /第二条/);
  assert.match(b.node('conv').innerHTML, /用户 · 排队中<\/div><div class="ubody">第一条/);
  // 前一条自己的任务结束（消息必已落盘，哪怕对账没命中）：它的回显才退出
  b.run('reconcileJob("sid", {id:"ja", status:"done"})');
  assert.equal(b.run('pendingEcho.sid'), undefined);
  assert.doesNotMatch(b.node('conv').innerHTML, /第一条/);
});

test('job 终态失败后回显标记发送失败', async () => {
  const b = boot(async(url) => {
    if(url === "/sessions/sid/message") return {ok:true, status:202, json:async()=>({job_id:"j1"})};
    if(url === "/jobs/j1") return response({status:"failed", error:"x"});
    return response({});
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; bindSendBox("sid", {})');
  b.node("msgbox").value = "hello";
  b.node("sendbtn").click();
  for(let i = 0; i < 30; i++) await Promise.resolve();
  assert.equal(b.run(`pendingEcho["sid"]?.failed`), true);
});

test('旧任务失败不污染最新一条回显', async () => {
  // 托管会话运行中可继续发送：第二条发送覆盖 pendingEcho 后，
  // 第一条的轮询循环才收到 job failed——文本守卫应拦住，不把新回显标成失败
  let gateJ1, gateJ2, post = 0, j1polls = 0, j2polls = 0;
  const b = boot(async(url) => {
    if(url === '/sessions/sid/message'){
      post++;
      return {ok:true, status:202, json:async()=>({job_id: post === 1 ? 'j1' : 'j2'})};
    }
    if(url === '/jobs/j1'){
      j1polls++;
      if(j1polls === 1) return new Promise(r => gateJ1 = r);   // 挂起第一条的轮询
      return response({status:'failed', error:'x'});
    }
    if(url === '/jobs/j2'){
      j2polls++;
      if(j2polls === 1) return new Promise(r => gateJ2 = r);   // 第二条也停在轮询，回显保持在场
      return response({status:'done'});
    }
    return response({});
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; bindSendBox("sid", {})');
  typeDraft(b, 'first');
  b.node('sendbtn').click();                        // 第一条发送并停在轮询
  for(let i = 0; i < 30; i++) await Promise.resolve();
  const firstToken = b.run('pendingEcho["sid"]?.token');
  assert.ok(firstToken >= 1);
  typeDraft(b, 'second');
  const p2 = b.node('sendbtn').onclick();           // 第二条发送，轮询同样挂起
  for(let i = 0; i < 30; i++) await Promise.resolve();
  const secondToken = b.run('pendingEcho["sid"]?.token');
  assert.ok(secondToken > firstToken);
  gateJ1(response({status:'failed', error:'x'}));    // 旧任务此时才失败
  for(let i = 0; i < 50; i++) await Promise.resolve();
  assert.equal(b.run(`pendingEcho["sid"]?.token`), secondToken,
    '旧任务的失败不应清除/影响最新回显');
  assert.equal(b.run(`pendingEcho["sid"]?.failed`), undefined,
    '旧任务的失败不应标记最新回显');
  gateJ2(response({status:'done'}));                 // 第二条 done：兜底清除自己的回显
  await p2;
  for(let i = 0; i < 30; i++) await Promise.resolve();
  assert.equal(b.run(`pendingEcho["sid"]`), undefined, 'done 终态应兜底清除回显');
});

test('renderConvList 对账：落盘回显退场，未落盘保留', () => {
  const b = boot();
  b.run(`convState = {id:"sid", total:1, hasMore:false, loadingEarlier:false,
    msgs:[{role:"user", ts:1, parts:[{type:"text", text:"hello"}]}]}`);
  b.run('pendingEcho["sid"] = {token:1, after:0}');
  b.run('renderConvList()');
  assert.equal(b.run('pendingEcho["sid"]'), undefined);
  assert.ok(!b.node('conv').innerHTML.includes('pending'), '落盘的回显不应再渲染');
  b.run('convState.msgs=[{role:"assistant",parts:[]}]; pendingEcho["sid"] = {token:2, after:0}');
  b.run('renderConvList()');
  assert.ok(b.node('conv').innerHTML.includes('pending'));
  assert.match(b.node('conv').innerHTML, /消息已提交/);
});

test('筛选：会话信息普通子串搜索覆盖元信息，大小写中文特殊字符空值与原排序', () => {
  const b=boot();
  const items=[{id:'a',title:'Alpha <x>',first_user_message:'开始',last_user_message:'最近请求',project:'/Repo',cwd:'/work',git_branch:'Feature',model:'Vendor-X',selected_model:'never-search'},
    {id:'b',title:'Beta',last_user_message:'second'}, {id:'empty'}];
  b.context.items=items;
  for(const query of [' alpha ','<x>','开始','最近','/repo','/WORK','feature','vendor-x']){
    b.context.query=query;
    assert.equal(b.run('filterProjectSessions(items,{query,filter:"all"}).map(s=>s.id).join()'),'a',query);
  }
  for(const query of ['never-search','.*','missing']){
    b.context.query=query; assert.equal(b.run('filterProjectSessions(items,{query,filter:"all"}).length'),0,query);
  }
  assert.equal(b.run('filterProjectSessions(items,{query:" ",filter:"all"}).map(s=>s.id).join()'),'a,b,empty');
});

test('筛选：单一状态与搜索AND，待审批严格正数，新回复独立于working与子代理', () => {
  const b=boot();
  b.run('const items=[{id:"a",title:"same",state:"working",hosted:true,pending_interactions:0},{id:"b",title:"same",state:"idle",pending_interactions:2,subagents_running:2},{id:"c",title:"other",state:"stale",pending_interactions:-1}]; unreadSessions.add("b")');
  for(const [filter,expected] of [['all','a,b,c'],['working','a'],['hosted','a'],['pending','b'],['unread','b']]){
    b.context.filter=filter;
    assert.equal(b.run('filterProjectSessions(items,{query:"",filter}).map(s=>s.id).join()'),expected);
  }
  assert.equal(b.run('filterProjectSessions(items,{query:"other",filter:"pending"}).length'),0);
});

test('筛选：稳定工具栏不随输入和快照重建，统计保留原总量，项目条件独立保留', async () => {
  const b=boot(frontendFetch);
  b.run('sessions=[{id:"a",title:"Alpha <x>",project:"/p",hosted:true,pending_interactions:2,state:"working",tokens:{output:10}},{id:"b",title:"Beta",project:"/p",state:"idle",tokens:{output:20}},{id:"c",title:"Gamma",project:"/q",state:"idle"}]; navigate({project:"/p",session:null})');
  const main=b.node('main'), search=b.node('sessionquery'), select=b.node('sessionfilter');
  assert.match(main.innerHTML,/<label[^>]*for="sessionquery"[^>]*>搜索会话信息/);
  assert.match(main.innerHTML,/<label[^>]*for="sessionfilter"/);
  const writes=main.htmlWrites;
  for(const text of ['A','Al','Alpha','中文']){
    search.value=text; search.dispatchEvent({type:'input',isComposing:true});
    assert.equal(main.htmlWrites,writes);
    assert.equal(search.value,text,'合成期间不改写输入值');
  }
  assert.equal(b.node('listcount').textContent,'匹配 0 / 共 2');
  assert.match(b.node('sessioncards').innerHTML,/没有匹配的会话/);
  assert.match(b.node('listmeta').textContent,/输出合计 30 tok/);
  assert.equal(b.node('pendingbadge').textContent,'待审批 2');
  assert.equal(b.node('hostedbadge').textContent,'托管 1');
  search.value='Alpha'; search.dispatchEvent({type:'input'});
  select.value='hosted'; select.dispatchEvent({type:'change'});
  assert.equal(b.node('listcount').textContent,'匹配 1 / 共 2');
  assert.match(b.node('sessioncards').innerHTML,/Alpha &lt;x&gt;/);
  assert.doesNotMatch(b.node('sessioncards').innerHTML,/Beta/);
  b.run('applySessions(sessions.map(s=>({...s,last_event_at:100})))');
  assert.equal(main.htmlWrites,writes); assert.equal(b.node('sessionquery'),search);
  assert.equal(b.node('ccpanel').ccPanel,'list:/p');
  b.run('navigate({project:"/q",session:null})');
  assert.equal(search.value,''); assert.equal(select.value,'all');
  search.value='Gamma'; search.dispatchEvent({type:'input'});
  b.run('navigate({project:"/p",session:"a"})'); await flush();
  b.run('navigate({project:"/p",session:null})');
  assert.equal(search.value,'Alpha'); assert.equal(select.value,'hosted');
  b.node('clearconditions').click();
  assert.equal(search.value,''); assert.equal(select.value,'all');
  assert.equal(b.node('listcount').textContent,'匹配 2 / 共 2');
  b.run('renderSessionList({cwd:"/empty",sessions:[],out:0})');
  assert.equal(b.node('listcount').textContent,'匹配 0 / 共 0');
  assert.match(b.node('sessioncards').innerHTML,/此项目暂无会话/);
});

test('未读：首次包括null只建基线，严格推进高水位，旧时间与stale不误报', () => {
  const b=boot(); b.run('renderMain=()=>{}');
  b.run('applySessions([{id:"a",last_turn_end_at:10},{id:"b",last_turn_end_at:null}])');
  assert.equal(b.run('unreadSessions.size'),0);
  b.run('applySessions([{id:"a",last_turn_end_at:11,subagents_running:2},{id:"b",last_turn_end_at:20},{id:"new",last_turn_end_at:999}])');
  assert.equal(b.run('unreadSessions.size'),2);
  b.run('unreadSessions.clear(); applySessions([{id:"a",last_turn_end_at:11},{id:"b",last_turn_end_at:19}]); applySessions([{id:"a",last_turn_end_at:null},{id:"b",last_turn_end_at:"bad"}])');
  assert.equal(b.run('unreadSessions.size'),0);
  b.run('applySessions([{id:"a",last_turn_end_at:10,state:"working"}]); applySessions([{id:"a",last_turn_end_at:11,state:"stale"}])');
  assert.equal(b.run('unreadSessions.size'),0);
  b.run('applySessions([{id:"a",last_turn_end_at:12,state:"working"}])');
  assert.equal(b.run('unreadSessions.has("a")'),true,'新一轮工作不清上一轮未读');
});

test('未读：详情成功展示且可见才清除，加载中失败隐藏均不清', async () => {
  let detailResolve, messagesResolve;
  const b=boot(async url=>{
    if(url==='/sessions/a') return new Promise(r=>detailResolve=r);
    if(url.includes('/messages')) return new Promise(r=>messagesResolve=r);
    return frontendFetch(url);
  });
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:null}]); applySessions([{id:"a",project:"/p",last_turn_end_at:10}]); navigate({project:"/p",session:"a"})');
  assert.equal(b.run('unreadSessions.has("a")'),true);
  detailResolve(response({error:'not ready'})); messagesResolve(response({messages:[]})); await flush();
  assert.equal(b.run('unreadSessions.has("a")'),true);
  b.context.document.hidden=true;
  b.run('renderConversation("a",true)'); detailResolve(response(detailData('a'))); messagesResolve(response({messages:[]})); await flush();
  assert.equal(b.run('unreadSessions.has("a")'),true);
  b.context.document.hidden=false;
  b.documentListeners.visibilitychange[0]();
  assert.equal(b.run('unreadSessions.has("a")'),false);
  assert.doesNotMatch(b.node('projs').innerHTML,/1 新回复/);
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:11}])');
  assert.equal(b.run('unreadSessions.has("a")'),true,'旧内容可见不能确认新完成');
  detailResolve(response(detailData('a'))); await flush();
  messagesResolve(response({size:1,total:0,end:0,messages:[]})); await flush();
  assert.equal(b.run('unreadSessions.has("a")'),false,'成功展示新水位消息后才清除');
  b.context.document.hidden=true;
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:12}])');
  assert.equal(b.run('unreadSessions.has("a")'),true);
  b.run('view={project:"/p",session:"b"}'); b.context.document.hidden=false;
  b.documentListeners.visibilitychange[0]();
  assert.equal(b.run('unreadSessions.has("a")'),true,'路由面板不一致不可清除');
});

test('未读：旧消息响应不能确认请求后推进的完成水位，成功追赶后才清除', async () => {
  let finish;
  const b=boot(async url=>url.includes('/messages')?new Promise(r=>finish=r):frontendFetch(url));
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); navigate({project:"/p",session:"a"}); renderMain=()=>renderSidebar(groupByProject()); const refreshes=[]; scheduleConvRefresh=id=>refreshes.push(id)');
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:2}])');
  finish(response({size:1,total:1,end:1,messages:[]})); await flush();
  assert.equal(b.run('unreadSessions.has("a")'),true,'旧响应不能消费新完成');
  assert.ok(b.run('refreshes.includes("a")'),'旧响应必须安排下一次刷新');
  assert.match(b.node('projs').innerHTML,/1 新回复/);
  const next=b.run('renderConversation("a",false)'); await flush();
  finish(response({size:2,total:2,end:2,messages:[{role:'assistant',parts:[]}]})); await flush();
  // 有新消息到达时会再重取末尾一小段（给已加载的工具消息补结果）：同样用新数据回答
  finish(response({size:2,total:2,end:2,start:0,messages:[{role:'assistant',parts:[]}]})); await next;
  assert.equal(b.run('unreadSessions.has("a")'),false);
  assert.doesNotMatch(b.node('projs').innerHTML,/1 新回复/);
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); applySessions([{id:"a",project:"/p",last_turn_end_at:2}])');
  assert.equal(b.run('unreadSessions.has("a")'),false,'旧快照不能重新点亮已读');
  b.run('navigate({project:"/p",session:null}); renderSessionList(groupByProject()[0])');
  assert.doesNotMatch(b.node('sessioncards').innerHTML,/新回复/);
});

test('未读：旧面板的新完成遇到消息失败或HTTP非200时保持未读，恢复可见不提前消费', async () => {
  for(const failure of ['throw','http','error']){
    let mode='ok';
    const b=boot(async url=>{
      if(url.includes('/messages')){
        if(mode==='throw') throw Error('offline');
        if(mode==='http') return {ok:false,status:503,json:async()=>({size:2,total:0,end:0,messages:[]})};
        if(mode==='error') return response({error:'not ready'});
        return response({size:1,total:0,end:0,messages:[]});
      }
      return frontendFetch(url);
    });
    b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); navigate({project:"/p",session:"a"})'); await flush();
    b.run('renderMain=()=>renderSidebar(groupByProject()); scheduleConvRefresh=()=>{}');
    b.context.document.hidden=true;
    b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:2}])');
    b.context.document.hidden=false; b.documentListeners.visibilitychange[0]();
    assert.equal(b.run('unreadSessions.has("a")'),true,'恢复可见仍只展示旧内容');
    mode=failure; await b.run('renderConversation("a",false)');
    assert.equal(b.run('unreadSessions.has("a")'),true,failure);
    // 可见面板也不能阻止下一次完成被标记。
    b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:3}])');
    assert.equal(b.run('unreadSessions.has("a")'),true);
    mode='ok'; await b.run('renderConversation("a",false)');
    assert.equal(b.run('unreadSessions.has("a")'),false,'成功消息刷新才清除');
  }
});

test('未读：分页未追到末尾不清除，最后一页或截断重取成功才能确认', async () => {
  let page={size:1,total:0,end:0,messages:[]};
  const b=boot(async url=>url.includes('/messages')?response(page):frontendFetch(url));
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); navigate({project:"/p",session:"a"})'); await flush();
  b.run('renderMain=()=>{}; const refreshes=[]; scheduleConvRefresh=id=>refreshes.push(id); applySessions([{id:"a",project:"/p",last_turn_end_at:2}])');
  page={size:2,total:3,end:2,messages:[{role:'assistant',parts:[]}]};
  await b.run('renderConversation("a",false)');
  assert.equal(b.run('unreadSessions.has("a")'),true);
  assert.ok(b.run('refreshes.includes("a")'));
  page={size:2,total:3,end:3,messages:[{role:'assistant',parts:[]}]};
  await b.run('renderConversation("a",false)');
  assert.equal(b.run('unreadSessions.has("a")'),false);
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:3}])');
  page={size:1,total:1,end:1,messages:[]};
  await b.run('renderConversation("a",false)');
  assert.equal(b.run('unreadSessions.has("a")'),false,'截断重取成功也可确认');
});

test('未读：初始分页未追完不确认，缺少完成时间的旧数据仍能正常展示', async () => {
  let page={size:1,total:3,end:2,messages:[]};
  const b=boot(async url=>url.includes('/messages')?response(page):frontendFetch(url));
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); applySessions([{id:"a",project:"/p",last_turn_end_at:2}]); const refreshes=[]; scheduleConvRefresh=id=>refreshes.push(id); navigate({project:"/p",session:"a"})'); await flush();
  assert.equal(b.run('unreadSessions.has("a")'),true);
  assert.ok(b.run('refreshes.includes("a")'));
  page={size:1,total:3,end:3,messages:[]}; await b.run('renderConversation("a",false)');
  assert.equal(b.run('unreadSessions.has("a")'),false);
  b.run('navigate({project:"/p",session:"legacy"})'); await flush();
  assert.equal(b.run('displayedSession'),'legacy');
  assert.equal(b.run('unreadSessions.has("legacy")'),false);
});

test('对话请求：旧初始响应不能回退新消息DOM、清新请求锁或重建新草稿', async () => {
  const waiting=[];
  const b=boot(async url=>url.includes('/messages')?new Promise(r=>waiting.push(r)):frontendFetch(url));
  b.run('renderMain=()=>{}; scheduleConvRefresh=()=>{}; view={project:"/p",session:"a"}; turnEndHighWater.set("a",10)');
  const old=b.run('renderConversation("a",true)');
  b.run('turnEndHighWater.set("a",20)');
  const newer=b.run('renderConversation("a",true)');
  const page=text=>response({size:20,total:1,end:1,messages:[{role:'assistant',parts:[{type:'text',text}]}]});
  waiting[1](page('NEW_REPLY')); await newer;
  typeDraft(b,'new input during refresh');
  const writes=b.node('main').htmlWrites;
  const latest=b.run('renderConversation("a",true)');
  waiting[0](page('OLD_REPLY')); await old;
  assert.equal(b.run('convState.msgs[0].parts[0].text'),'NEW_REPLY');
  assert.match(b.node('conv').innerHTML,/NEW_REPLY/);
  assert.doesNotMatch(b.node('conv').innerHTML,/OLD_REPLY/);
  assert.equal(b.node('main').htmlWrites,writes);
  assert.equal(b.node('msgbox').value,'new input during refresh');
  assert.notEqual(b.run('convLoading'),null,'旧finally不能解除新请求锁');
  assert.equal(b.run('displayedTurnEnd.get("a")'),20);
  waiting[2](page('LATEST_REPLY')); await latest;
  assert.match(b.node('conv').innerHTML,/LATEST_REPLY/);
  assert.equal(b.node('msgbox').value,'new input during refresh');
});

test('对话请求：分页、增量与截断fallback被force刷新取代，A-B-A拒旧实例', async () => {
  for(const stage of ['earlier','incremental','fallback','navigation']){
    const waiting=[]; let delayed=false;
    const b=boot(async url=>delayed&&url.includes('/messages')?new Promise(r=>waiting.push([url,r])):frontendFetch(url));
    b.run('renderMain=()=>{}; view={project:"/p",session:"a"}');
    await b.run('renderConversation("a",true)');
    b.run('convState.hasMore=true; convState.size=10; convState.total=10; convState.cursor=10; convState.start=5');
    delayed=true;
    const old=b.run(stage==='earlier'?'loadEarlier()':'renderConversation("a",false)'); await flush();
    if(stage==='fallback'){
      waiting.shift()[1](response({size:0,total:0,end:0,messages:[]})); await flush();
      assert.match(waiting[0][0],/limit=100/);
    }
    if(stage==='navigation') b.run('navigate({project:"/p",session:"b"}); navigate({project:"/p",session:"a"})');
    const newer=b.run(stage==='navigation'?'renderConversation("a",false)':'renderConversation("a",true)'); await flush();
    waiting.pop()[1](response({size:20,total:1,end:1,messages:[{role:'user',parts:[{type:'text',text:'CURRENT'}]}]})); await newer;
    const writes=b.node('conv').htmlWrites;
    waiting.shift()[1](response({size:10,total:10,end:10,start:0,messages:[{role:'user',parts:[{type:'text',text:'STALE'}]}]})); await old;
    assert.equal(b.node('conv').htmlWrites,writes,stage);
    assert.equal(b.run('convState.msgs[0].parts[0].text'),'CURRENT',stage);
    assert.match(b.node('conv').innerHTML,/CURRENT/);
  }
});

test('未读：已读水位不被更晚返回的旧请求回退，初始与截断重取HTTP失败不确认', async () => {
  const waiting=[];
  const b=boot(async url=>url.includes('/messages')?new Promise(r=>waiting.push(r)):frontendFetch(url));
  b.run('renderMain=()=>{}; scheduleConvRefresh=()=>{}; applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); view={project:"/p",session:"a"}');
  const old=b.run('renderConversation("a",true)');
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:2}])');
  const newer=b.run('renderConversation("a",true)');
  waiting[1](response({size:2,total:0,end:0,messages:[]})); await newer;
  assert.equal(b.run('unreadSessions.has("a")'),false);
  waiting[0](response({size:1,total:0,end:0,messages:[]})); await old;
  assert.equal(b.run('displayedTurnEnd.get("a")'),2);
  assert.equal(b.run('unreadSessions.has("a")'),false);
  for(const stage of ['initial','detail','truncated']){
    let failing=false;
    const c=boot(async url=>{
      if(failing && (stage==='detail'?url==='/sessions/a':url.includes('/messages') &&
          (stage==='initial'||!url.includes('?from='))))
        return {ok:false,status:503,json:async()=>({size:0,total:0,end:0,messages:[]})};
      if(url.includes('/messages')) return response({size:failing?0:1,total:0,end:0,messages:[]});
      return frontendFetch(url);
    });
    c.run('renderMain=()=>{}; scheduleConvRefresh=()=>{}; applySessions([{id:"a",project:"/p",last_turn_end_at:1}]); view={project:"/p",session:"a"}');
    if(stage!=='initial') await c.run('renderConversation("a",true)');
    c.run('applySessions([{id:"a",project:"/p",last_turn_end_at:2}])');
    failing=true; await c.run('renderConversation("a",false)');
    assert.equal(c.run('unreadSessions.has("a")'),true,stage+' HTTP失败不能确认');
    failing=false; await c.run('renderConversation("a",false)');
    assert.equal(c.run('unreadSessions.has("a")'),false,stage+' 重试成功才确认');
  }
});

test('未读：全局snapshot与HTTP共用高水位，旧HTTP不得覆盖更新SSE列表', async () => {
  let finish;
  const b=boot(async url=>url==='/sessions'?new Promise(r=>finish=r):frontendFetch(url));
  b.run('applySessions([{id:"a",project:"/p",last_turn_end_at:1}])');
  const pending=b.run('load()');
  b.run('onGlobalSse({data:JSON.stringify({type:"snapshot",seq:1,data:{sessions:[{id:"a",project:"/p",last_turn_end_at:3,title:"new"}]}})})');
  finish(response([{id:'a',project:'/p',last_turn_end_at:2,title:'old'}])); await pending;
  assert.equal(b.run('sessions[0].title'),'new');
  assert.equal(b.run('unreadSessions.has("a")'),true);
  assert.match(b.node('projs').innerHTML,/1 新回复/);
  assert.match(b.node('sessioncards').innerHTML,/新回复/);
  b.run('onGlobalSse({data:JSON.stringify({type:"turn_finished",seq:2,session:"a",data:{}})})');
  b.run('unreadSessions.clear(); applySessions([{id:"a",project:"/p",last_turn_end_at:3}])');
  assert.equal(b.run('unreadSessions.size'),0,'事件不另建标记判据，重复snapshot也不重复标记');
  assert.doesNotMatch(b.node('projs').innerHTML,/1 新回复/);
});

const flush = async () => { for(let i=0;i<40;i++) await Promise.resolve(); };
const detailData = id => ({id,cwd:'/p',project:'/p',state:'idle',tokens:{},tool_uses:{},subagents:[],tasks:[]});
const frontendFetch = async url => {
  if(url.startsWith('/cc-switch?')) return response({model_options:[]});
  if(url.includes('/messages')) return response({size:1,total:0,messages:[]});
  if(url.endsWith('/jobs')) return response({session:url.split('/')[2],running:[],queued:[],recent:[]});
  if(url==='/sessions') return response(['a','b'].map(detailData));
  if(url.startsWith('/sessions/')) return response(detailData(url.split('/')[2]));
  throw Error('unexpected fetch '+url);
};
function typeDraft(b, text){ b.node('msgbox').value=text; b.node('msgbox').dispatchEvent({type:'input'}); }

test('草稿：会话、列表、新建项目与浏览器前进后退隔离，托管重建保留', async () => {
  const b=boot(frontendFetch);
  b.run('sessions=[{id:"a",project:"/p"},{id:"b",project:"/q"}]; navigate({project:"/p",session:"a"})');
  await flush(); typeDraft(b,' A raw \n');
  b.run('navigate({project:"/q",session:"b"})'); await flush();
  assert.equal(b.node('msgbox').value,''); typeDraft(b,'B');
  b.run('navigate({project:"/p",session:null}); navigate({project:"/p",new:true})');
  assert.equal(b.node('msgbox').value,''); typeDraft(b,'new P');
  b.run('navigate({project:"/q",new:true})');
  assert.equal(b.node('msgbox').value,''); typeDraft(b,'new Q');
  b.location.pathname='/p/p/new'; b.run('onPopState()');
  assert.equal(b.node('msgbox').value,'new P');
  b.location.pathname='/p/q/new'; b.run('onPopState()');
  assert.equal(b.node('msgbox').value,'new Q');
  b.run('navigate({project:"/p",session:"a"})'); await flush();
  assert.equal(b.node('msgbox').value,' A raw \n');
  typeDraft(b,'after hosting'); b.run('curPanel=null; renderConversation("a",true)'); await flush();
  assert.equal(b.node('msgbox').value,'after hosting');
  // 导航必须按旧 DOM 的 key 保存，即使 curPanel 已被托管更新清空。
  b.node('msgbox').value='programmatic final'; b.run('curPanel=null; navigate({project:"/q",session:"b"})'); await flush();
  assert.equal(b.node('msgbox').value,'B');
  assert.equal(b.run('messageDrafts.get("a").text'),'programmatic final');
});

test('草稿：延迟202只清源提交版本，不清其他面板或后续同文输入，失败保留', async () => {
  for(const mode of ['switch','edit','same','clear','failure','route-only']){
    let finish;
    const b=boot(async(url,opts={})=>url==='/sessions/a/message'
      ? new Promise(resolve=>finish=resolve) : frontendFetch(url));
    b.context.setTimeout = callback => { callback(); return 1; };
    b.context.fetch=async(url,opts={})=>{
      if(url==='/sessions/a/message') return new Promise(resolve=>finish=resolve);
      if(url==='/jobs/j') return response({status:'done'});
      if(mode==='route-only' && url.startsWith('/sessions/b')) return new Promise(()=>{});
      return frontendFetch(url);
    };
    b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{hosted:true,hosted_id:"h"})');
    typeDraft(b,' raw '); const pending=b.node('sendbtn').onclick();
    if(mode==='switch'){
      b.run('navigate({project:"/q",session:"b"})'); await flush(); typeDraft(b,'B unsent');
    }else if(mode==='edit') typeDraft(b,'later');
    else if(mode==='same'){ typeDraft(b,'different'); typeDraft(b,' raw '); }
    else if(mode==='route-only') b.run('view={project:"/q",session:"b"}');
    finish(mode==='failure' ? {ok:false,status:500,json:async()=>({error:'no'})}
      : {ok:true,status:202,json:async()=>({job_id:'j'})});
    await pending; await flush();
    assert.equal(b.run('messageDrafts.get("a").text'),
      ['switch','clear','route-only'].includes(mode)?'':mode==='edit'?'later':' raw ',mode);
    if(mode==='switch') assert.equal(b.node('msgbox').value,'B unsent');
    if(mode==='same') assert.equal(b.node('msgbox').value,' raw ');
    if(mode==='clear') assert.equal(b.node('msgbox').value,'');
    if(mode==='route-only') assert.equal(b.node('msgbox').value,' raw ','路由已切但旧面板还在时不能清DOM');
  }
});

test('草稿：加载期间旧输入框不能在202后导航时复活已提交草稿', async () => {
  for(const revisit of [false,true]){
    let finishPost, delayA = false;
    const delayedA = [];
    const b=boot(async(url,opts={})=>{
      if(url==='/sessions/a/message') return new Promise(resolve=>finishPost=resolve);
      if(url==='/jobs/j') return response({status:'done'});
      if(delayA && url.startsWith('/sessions/a'))
        return new Promise(resolve=>delayedA.push([url,resolve]));
      if(url.startsWith('/sessions/b')) return new Promise(()=>{});
      return frontendFetch(url);
    });
    b.context.setTimeout=callback=>{callback();return 1;};
    b.run('sessions=[{id:"a",project:"/p"},{id:"b",project:"/p"}]; navigate({project:"/p",session:"a"})');
    await flush(); typeDraft(b,'submitted');
    const pending=b.node('sendbtn').onclick();
    b.run('navigate({project:"/p",session:"b"})');
    finishPost({ok:true,status:202,json:async()=>({job_id:'j'})});
    await pending; await flush();
    assert.equal(b.run('messageDrafts.get("a").text'),'');
    assert.equal(b.node('msgbox').value,'submitted','加载期间仍是旧输入框');
    if(revisit){
      delayA=true;
      b.run('navigate({project:"/p",session:"a"})');
    }
    b.run('navigate({project:"/p",session:null})');
    assert.equal(b.run('messageDrafts.get("a").text'),'','即使路由再次匹配A，旧版本也不能写回');
    delayA=false;
    for(const [url,resolve] of delayedA) resolve(await frontendFetch(url));
    await flush();
    b.run('navigate({project:"/p",session:"a"})'); await flush();
    assert.equal(b.node('msgbox').value,'');
    typeDraft(b,'new unsent');
    b.run('navigate({project:"/p",session:null})');
    assert.equal(b.run('messageDrafts.get("a").text'),'new unsent');
  }
});

test('草稿：直接返回旧DOM的A成功加载后同步过期版本且保留请求期间输入', async () => {
  for(const edit of [false,true]){
    let finishPost, delayA=false;
    const delayed=[]; const sent=[];
    const b=boot(async(url,opts={})=>{
      if(url==='/sessions/a/message'){
        sent.push(JSON.parse(opts.body).text);
        if(sent.length===1) return new Promise(r=>finishPost=r);
        return {ok:true,status:202,json:async()=>({job_id:'j'})};
      }
      if(url==='/jobs/j') return response({status:'done'});
      if(url.startsWith('/sessions/b')) return new Promise(()=>{});
      if(delayA && url.startsWith('/sessions/a')) return new Promise(r=>delayed.push([url,r]));
      return frontendFetch(url);
    });
    b.context.setTimeout=callback=>{callback();return 1;};
    b.run('sessions=[{id:"a",project:"/p"},{id:"b",project:"/p"}]; navigate({project:"/p",session:"a"})');
    await flush(); typeDraft(b,'submitted');
    const pending=b.node('sendbtn').onclick();
    b.run('navigate({project:"/p",session:"b"})');
    finishPost({ok:true,status:202,json:async()=>({job_id:'j'})}); await pending; await flush();
    delayA=true; b.run('navigate({project:"/p",session:"a"})');
    if(edit) typeDraft(b,'during request');
    delayA=false;
    for(const [url,resolve] of delayed) resolve(await frontendFetch(url));
    await flush();
    assert.equal(b.node('msgbox').value,edit?'during request':'','直接复用DOM，不通过列表重建');
    typeDraft(b,edit?'during request + next':'next');
    await b.node('sendbtn').onclick(); await flush();
    assert.deepEqual(sent,['submitted',edit?'during request + next':'next']);
  }
});

test('新建回显：提交1000、user1000.1、发现sid1002，running即可对账且不借发现时窗口', async () => {
  for(const hosted of [false,true]){
    let now=1000000; const jobs=[];
    const user={role:'user',ts:1000.1,parts:[{type:'text',text:'first'}]};
    const b=boot(async(url,opts={})=>{
      if((url==='/new'||url==='/hosted')&&opts.method==='POST') return {status:202,json:async()=>({job_id:'j',hosted_id:hosted?'hid':undefined})};
      if(url==='/jobs/j') return new Promise(r=>jobs.push(r));
      if(url==='/hosted/list') return response([{hosted_id:'hid',session_id:'created'}]);
      if(url.includes('/messages')) return response({size:10,total:1,end:1,messages:[user]});
      return frontendFetch(url);
    });
    b.context.Date=class extends Date {static now(){return now;}};
    b.context.setTimeout=callback=>{callback();return 1;};
    b.run('sessions=[{id:"created",project:"/p"}]; navigate({project:"/p",new:true})');
    b.node('hostcb').checked=hosted; typeDraft(b,'first');
    const pending=b.node('sendbtn').onclick(); await flush();
    now=1002000;
    // 用户可在sid发现查询返回前从列表进入已出现的会话；其中已有本次user。
    b.run('navigate({project:"/p",session:"created"})'); await flush();
    // 回显搬到发现的 sid 上时仍是提交时的水位，不借发现会话时的窗口。
    // 搬过去后任务转为 running 会立即重画：真实 user 已可见，回显当场退场，
    // 所以水位要在搬移完成、对账之前采样
    b.run('var moved=null; const _rj=reconcileJob; reconcileJob=(...a)=>{'
        + 'if(pendingEcho.created&&!moved) moved={...pendingEcho.created}; return _rj(...a);};');
    jobs.shift()(response({status:'running',session:hosted?'hid':undefined,result_session_id:hosted?undefined:'created'})); await flush();
    assert.equal(b.run('sendJobs.created.status'),'running');
    assert.equal(b.run('moved?.submittedAt'),1000);
    assert.equal(b.run('moved?.after'),0);
    assert.equal(b.run('pendingEcho.created'),undefined,'真实user已落盘，无须等job终态清回显');
    assert.doesNotMatch(b.node('conv').innerHTML,/pending/);
    jobs.shift()(response({status:'done',session:'created'})); await pending;
  }
});

test('新建会话：发现的会话里回显同样显示服务端打码正文，不渲染草稿', async () => {
  let now=1000000; const jobs=[];
  const b=boot(async(url,opts={})=>{
    if(url==='/new'&&opts.method==='POST') return {status:202,json:async()=>({job_id:'j',status:'running',text:'<redacted-token> first'})};
    if(url==='/jobs/j') return new Promise(r=>jobs.push(r));
    if(url.includes('/messages')) return response({size:10,total:0,end:0,messages:[]});
    return frontendFetch(url);
  });
  b.context.Date=class extends Date {static now(){return now;}};
  b.context.setTimeout=callback=>{callback();return 1;};
  b.run('sessions=[{id:"created",project:"/p"}]; navigate({project:"/p",new:true})');
  typeDraft(b,'ghp_SYNTHETIC_TEST_SECRET first');
  const pending=b.node('sendbtn').onclick(); await flush();
  // 转录里还没有这条消息：进入发现的会话后气泡显示服务端口径的正文
  jobs.shift()(response({status:'running',result_session_id:'created'})); await flush();
  b.run('renderConvList()');
  assert.match(b.node('conv').innerHTML, /&lt;redacted-token&gt; first/);
  assert.match(b.node('conv').innerHTML, /用户 · 处理中/);
  assert.doesNotMatch(b.node('conv').innerHTML + b.run('JSON.stringify(pendingEcho)'), /SYNTHETIC_TEST_SECRET/);
  jobs.shift()(response({status:'done',session:'created'})); await pending;
});

test('新建校正：持续采用job.session，保留echo与草稿，不抢切走路由或覆盖较新目标', async () => {
  for(const mode of ['stay','leave','occupied']){
    const jobs=[];
    const b=boot(async(url,opts={})=>{
      if(url==='/hosted'&&opts.method==='POST') return {status:202,json:async()=>({job_id:'j',hosted_id:'hid'})};
      if(url==='/hosted/list') return response([{hosted_id:'hid',session_id:'pregenerated'}]);
      if(url==='/jobs/j') return new Promise(r=>jobs.push(r));
      return frontendFetch(url);
    });
    b.context.setTimeout=callback=>{callback();return 1;};
    b.run('sessions=[{id:"a",project:"/p"}]; navigate({project:"/p",new:true})');
    b.node('hostcb').checked=true; typeDraft(b,'first');
    const pending=b.node('sendbtn').onclick(); await flush();
    jobs.shift()(response({status:'running',session:'hid'})); await flush();
    assert.equal(b.run('view.session'),'pregenerated','hosted id不能当作sid');
    const echo=b.run('pendingEcho.pregenerated');
    typeDraft(b,'unsent next');
    if(mode==='leave'){b.run('navigate({project:"/p",session:"a"})');await flush();typeDraft(b,'other page');}
    if(mode==='occupied') b.run('sendJobs.corrected={token:999,jobId:"second",status:"running"}; pendingEcho.corrected={token:999,text:"second"}; saveMessageDraft("corrected","target draft"); modelDrafts.corrected={value:"target-model",version:999}');
    jobs.shift()(response({status:'running',session:'corrected',result_session_id:'corrected'})); await flush();
    assert.equal(b.run('sendJobs.pregenerated'),undefined,mode+'释放旧sid源');
    assert.equal(b.run('pendingEcho.pregenerated'),undefined);
    if(mode==='occupied'){
      await pending;
      assert.equal(b.run('sendJobs.corrected.token'),999);
      assert.equal(b.run('pendingEcho.corrected.text'),'second');
      assert.equal(b.run('modelDrafts.corrected.value'),'target-model');
      assert.equal(b.run('messageDrafts.get("corrected").text'),'target draft');
      assert.equal(b.run('view.session'),'pregenerated');
    }else{
      assert.equal(b.run('sendJobs.corrected.jobId'),'j');
      assert.equal(b.run('pendingEcho.corrected'),echo,'沿用原始echo对象');
      assert.equal(b.run('view.session'),mode==='leave'?'a':'corrected');
      assert.equal(b.node('msgbox').value,mode==='leave'?'other page':'unsent next');
      if(mode==='stay') assert.equal(b.run('messageDrafts.get("corrected").text'),'unsent next');
      jobs.shift()(response({status:'done',session:'corrected'})); await pending;
    }
  }
});

test('新建源槽：发现sid前目标有较新提交仍释放源且不接管目标', async () => {
  let finishJob;
  const b=boot(async(url,opts={})=>{
    if(url==='/new') return {status:202,json:async()=>({job_id:'first'})};
    if(url==='/jobs/first') return new Promise(r=>finishJob=r);
    return frontendFetch(url);
  });
  b.context.setTimeout=callback=>{callback();return 1;};
  b.run('sessions=[{id:"created",project:"/p"}]; navigate({project:"/p",new:true})');
  typeDraft(b,'first'); const sending=b.node('sendbtn').onclick(); await flush();
  b.run('navigate({project:"/p",session:"created"}); sendJobs.created={token:999,jobId:"second",status:"running"}; pendingEcho.created={token:999,text:"second"}');
  await flush();
  finishJob(response({status:'running',result_session_id:'created'})); await sending;
  assert.equal(b.run('sendJobs["new:/p"]'),undefined);
  assert.equal(b.run('sendJobs.created.token'),999);
  assert.equal(b.run('pendingEcho.created.text'),'second');
  b.run('navigate({project:"/p",new:true})');
  assert.equal(b.node('sendbtn').disabled,false);
});

test('草稿：新建202及sid迁移保护源页面、后续输入和目标已有草稿', async () => {
  for(const mode of ['stay','leave','occupied','unchanged','failure']){
    for(const hosted of [false,true]){
      let finishPost, finishJob;
      const b=boot(async(url,opts={})=>{
        if((url==='/new'||url==='/hosted')&&opts.method==='POST') return new Promise(r=>finishPost=r);
        if(url==='/jobs/j') return new Promise(r=>finishJob=r);
        if(url==='/hosted/list') return response([{hosted_id:'h',session_id:'created'}]);
        return frontendFetch(url);
      });
      b.context.setTimeout=callback=>{callback();return 1;};
      b.run('sessions=[{id:"a",project:"/p"},{id:"b",project:"/q"}]; navigate({project:"/p",new:true})');
      b.node('hostcb').checked=hosted; typeDraft(b,'first');
      const pending=b.node('sendbtn').onclick();
      if(mode==='leave') { typeDraft(b,'left unsent'); b.run('navigate({project:"/q",new:true})'); typeDraft(b,'other project'); }
      else if(mode!=='unchanged'&&mode!=='failure') typeDraft(b,'unsent next');
      if(mode==='occupied') b.run('saveMessageDraft("created","existing target")');
      finishPost(mode==='failure'?{ok:false,status:500,json:async()=>({error:'no'})}
        :{ok:true,status:202,json:async()=>({job_id:'j',hosted_id:'h'})});
      await flush();
      if(mode!=='failure') finishJob(response({status:'done',result_session_id:'created'}));
      await pending; await flush();
      if(mode==='leave'){
        assert.equal(b.run('view.project'),'/q'); assert.equal(b.node('msgbox').value,'other project');
        assert.equal(b.run('messageDrafts.get("new:/p").text'),'left unsent');
        assert.equal(b.run('messageDrafts.has("created")'),false);
      }else if(mode==='failure') assert.equal(b.node('msgbox').value,'first');
      else{
        assert.equal(b.run('view.session'),'created');
        assert.equal(b.node('msgbox').value,mode==='occupied'?'existing target':mode==='unchanged'?'':'unsent next');
        assert.equal(b.run('messageDrafts.get("new:/p").text'),mode==='occupied'?'unsent next':'');
      }
    }
  }
});


test('管理：scope、alias 搜索与稳定置顶，不改变完整项目集', () => {
 const b=boot(); b.context.items=[{id:'a',project:'/p',title:'原题',alias:'<别名>',archived:true,pinned:true},{id:'b',project:'/p'},{id:'c',project:'/p',pinned:true},{id:'d',project:'/p',pinned:true}];
 assert.equal(b.run('filterProjectSessions(items,{}).map(s=>s.id).join()'),'c,d,b');
 assert.equal(b.run('filterProjectSessions(items,{scope:"all",query:"原题"}).map(s=>s.id).join()'),'a');
 assert.equal(b.run('filterProjectSessions(items,{scope:"archived"}).map(s=>s.id).join()'),'a');
 assert.equal(b.run('sessTitle(items[0])'),'<别名>');
 assert.equal(b.run('items.map(s=>s.id).join()'),'a,b,c,d');
 b.run('sessions=items; renderSessionList(groupByProject()[0])');
 assert.equal(b.node('listcount').textContent,'匹配 3 / 共 4');
 assert.match(b.node('main').innerHTML,/sessionscope/);
 b.run('listConditions("/p").scope="archived"; renderSessionList(groupByProject()[0])');
 assert.match(b.node('sessioncards').innerHTML,/&lt;别名&gt;/);
 assert.equal(b.run('groupByProject()[0].sessions.length'),4);
});

test('管理：metadata 统一拒旧、POST串行不改回合水位，详情标题软更新', async () => {
 const pending=[]; const requests=[];
 const b=boot((url,opts={})=>{if(url.endsWith('/metadata')){requests.push(JSON.parse(opts.body)); return new Promise(r=>pending.push(r));}return frontendFetch(url);});
 b.run('applySessions([{id:"a",project:"/p",title:"原题",alias:null,metadata_revision:1,last_turn_end_at:10}]); view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}');
 b.run('applySessionDetail({id:"a",title:"原题",alias:"服务器",metadata_revision:3,state:"idle"})');
 assert.equal(b.node('detailtitle').textContent,'服务器');
 const first=b.run('saveMetadata("a",{pinned:true})'); const second=b.run('saveMetadata("a",{archived:true})');
 await flush(); assert.equal(requests.length,1);
 pending.shift()(response({id:'a',alias:'旧POST',pinned:true,archived:false,metadata_revision:2})); await flush();
 assert.equal(requests.length,2); assert.equal(b.run('sessions[0].alias'),'服务器');
 pending.shift()(response({id:'a',alias:'服务器',pinned:true,archived:true,metadata_revision:4})); await first; await second;
 assert.equal(b.run('sessions[0].archived'),true); assert.equal(b.run('turnEndHighWater.get("a")'),10);
 b.run('applySessions([{id:"a",project:"/p",title:"原题",alias:"陈旧SSE",metadata_revision:1,last_turn_end_at:10}])');
 assert.equal(b.run('sessions[0].alias'),'服务器'); assert.equal(b.run('view.session'),'a');
});

test('待处理：精确route、跨项目归档汇总、返回与零入口', async () => {
 const b=boot(frontendFetch);
 assert.equal(b.run('routePath({pending:true})'),'/pending'); assert.equal(b.run('parseRoute("/pending").pending'),true); assert.equal(b.run('parseRoute("/pending/no")'),null);
 b.run('sessions=[{id:"a",project:"/p",pending_interactions:2,archived:true,alias:"<待办>",state:"working"},{id:"b",project:"/q",pending_interactions:1,state:"idle"}]; listConditions("/p").query="missing"; navigate({pending:true,project:null,session:null,new:false})');
 assert.equal(b.location.pathname,'/pending'); assert.equal(b.run('view.project'),null);
 assert.match(b.node('main').innerHTML,/2 个会话 \/ 3 项待处理/); assert.match(b.node('main').innerHTML,/已归档/); assert.match(b.node('main').innerHTML,/&lt;待办&gt;/);
 b.node('main').dispatchEvent({type:'click',target:{closest:selector=>selector==='.scard'?{dataset:{id:'b'}}:null}}); await flush();
 assert.equal(b.run('view.project'),'/q'); assert.equal(b.run('view.session'),'b');
 b.location.pathname='/pending'; b.run('onPopState(); sessions=[]; renderMain()');
 assert.match(b.node('main').innerHTML,/暂无待处理事项/); assert.equal(b.node('pendingbadge').style.display,'inline-block');
});

test('托管列表：精确route、按项目分组、进入会话与空态', async () => {
 const b=boot(frontendFetch);
 assert.equal(b.run('routePath({hosted:true})'),'/hosted'); assert.equal(b.run('parseRoute("/hosted").hosted'),true); assert.equal(b.run('parseRoute("/hosted/no")'),null);
 b.run('sessions=[{id:"a",project:"/p",hosted:true,alias:"<常驻>",state:"working"},{id:"b",project:"/q",state:"idle"}]; navigate({hosted:true,project:null,session:null,new:false})');
 assert.equal(b.location.pathname,'/hosted'); assert.equal(b.run('view.project'),null);
 assert.match(b.node('main').innerHTML,/1 个会话正在托管/); assert.match(b.node('main').innerHTML,/托管中/); assert.match(b.node('main').innerHTML,/&lt;常驻&gt;/);
 assert.doesNotMatch(b.node('main').innerHTML,/data-id="b"/,'非托管会话不出现在列表');
 b.node('main').dispatchEvent({type:'click',target:{closest:selector=>selector==='.scard'?{dataset:{id:'a'}}:null}}); await flush();
 assert.equal(b.run('view.project'),'/p'); assert.equal(b.run('view.session'),'a');
 b.location.pathname='/hosted'; b.run('onPopState(); sessions=[]; renderMain()');
 assert.match(b.node('main').innerHTML,/暂无托管会话/); assert.equal(b.node('hostedbadge').style.display,'none');
});


test('配置页路由与入口：/profiles 解析、header 配置按钮与样式', () => {
  const b = boot(async () => response({}));
  assert.deepEqual({...b.run('parseRoute("/profiles")')},
    {profiles: true, project: null, session: null, new: false});
  assert.equal(b.run('parseRoute("/profiles/x")'), null);
  assert.equal(b.run('routePath({profiles:true,project:null,session:null,new:false})'), '/profiles');
  assert.match(html, /<button id="profbtn" class="back" aria-label="cc-switch 配置"[^>]*>🔧<span class="hdr-label"> 配置<\/span><\/button>/);
  assert.match(html, /body\.insession #notifybtn,body\.insession #sysbtn,body\.insession #usagebtn,\s*body\.insession #profbtn\{display:none!important\}/);
  b.run('sessions=[{id:"a",project:"/p"}]; navigate({project:"/p",session:null,new:false})');
  b.node('profbtn').click();
  assert.equal(b.run('view.profiles'), true);
  assert.equal(b.location.pathname, '/profiles');
  assert.match(b.node('main').innerHTML, /id="profilespage"/);
});

test('配置管理页：已有 private 未初始化需确认，替换凭据留空 URL 保持原地址', async () => {
  const calls = [], confirms = [];
  let status = {
    initialized: false, private_exists: true, token_set: true,
    base_url: 'https://gateway.example/…', reason: 'cc-switch 尚未初始化',
    profiles: [], builtin_profiles: [], env_available: false, available: false,
    global_view: null, default_model: null, default_effort: null,
    project_profile: null, project_model: null,
    project_default_model: null, project_default_effort: null,
  };
  const b = boot(async (url, opts = {}) => {
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    calls.push([url, method, body]);
    if (url === '/cc-switch' && method === 'GET') return response(status);
    if (url === '/cc-switch/init' && method === 'POST') {
      status = {...status, initialized: true, env_available: true, available: true,
        profiles: ['glm'], builtin_profiles: ['glm'], reason: null};
      return response({...status, affected_hosted: 0});
    }
    if (url === '/cc-switch/base' && method === 'GET')
      return response({content: {env: {}}, revision: 'b1'});
    if (url.startsWith('/cc-switch/profile?')) {
      const name = decodeURIComponent(url.split('name=')[1]);
      return response({name, builtin: true, model_options: [], default_model: null, default_effort: null});
    }
    throw Error('unexpected fetch ' + method + ' ' + url);
  }, {confirm: msg => { confirms.push(msg); return true; }});
  b.run('navigate({profiles:true,project:null,session:null,new:false})');
  await flush(); await flush();
  assert.match(b.node('profstate').innerHTML, /检测到已有 ~\/\.cc-switch\/private\.json/);
  assert.match(b.node('profstate').innerHTML, /初始化并替换凭据/);
  assert.equal(b.node('ccurl').value, '');
  assert.match(b.node('profstate').innerHTML, /placeholder="留空保持当前地址/);
  b.node('cctoken').value = 'sk-new-secret';
  await b.node('ccinit').click();
  await flush(); await flush();
  assert.equal(confirms.length, 1);
  const call = calls.find(item => item[0] === '/cc-switch/init' && item[1] === 'POST');
  assert.deepEqual(call[2], {token: 'sk-new-secret', base_url: '', confirm: true, keep_base_url: true});
  assert.match(b.node('profstate').innerHTML, /已设置/);
});

test('配置管理页：初始化、凭据编辑、base、同步、profile 增删改与全局应用', async () => {
  const calls = [], confirms = [];
  let initialized = false;
  let profiles = ['glm', 'custom'];
  const builtin = ['glm'];
  let baseRevision = 'b1';
  let baseContent = {env: {ANTHROPIC_MODEL: 'base-model', ANTHROPIC_AUTH_TOKEN: '__CC_SWITCH_KEEP__'}};
  let editRevision = 'r1';
  let editContent = {env: {ANTHROPIC_AUTH_TOKEN: '__CC_SWITCH_KEEP__', ANTHROPIC_MODEL: 'custom-model'}, model: 'custom-top'};
  const statusObj = () => ({
    initialized, available: true, env_available: initialized,
    reason: initialized ? null : '尚未初始化',
    profiles: initialized ? profiles.slice() : [],
    builtin_profiles: initialized ? builtin.slice() : [],
    token_set: initialized,
    base_url: initialized ? 'https://gateway.example/…' : null,
    global_view: initialized ? {scope: 'global', source_path: '/home/me/.claude/settings.json',
      profile: 'glm', model: 'glm-model', base_url: 'https://gateway.example/…', token_set: true} : null,
    default_model: null, default_effort: null,
    project_profile: null, project_model: null,
    project_default_model: null, project_default_effort: null,
  });
  const b = boot(async (url, opts = {}) => {
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    calls.push([url, method, body, opts.headers || {}]);
    if (url === '/cc-switch' && method === 'GET') return response(statusObj());
    if (url === '/cc-switch/init' && method === 'POST') {
      initialized = true;
      return response({...statusObj(), affected_hosted: 2});
    }
    if (url === '/cc-switch/base' && method === 'GET')
      return response({content: baseContent, revision: baseRevision});
    if (url === '/cc-switch/base' && method === 'POST') {
      baseRevision = 'b2';
      baseContent = JSON.parse(body.content);
      return response({content: baseContent, revision: baseRevision, affected_hosted: 1});
    }
    if (url.startsWith('/cc-switch/profile/edit?'))
      return response({name: 'custom', content: editContent, revision: editRevision, builtin: false});
    if (url.startsWith('/cc-switch/profile?')) {
      const name = decodeURIComponent(url.split('name=')[1]);
      return response({name, builtin: builtin.includes(name),
        model_options: [{name: 'Sonnet: ' + name + '-sonnet', model: name + '-sonnet'}],
        default_model: name + '-default', default_effort: 'high'});
    }
    if (url === '/cc-switch/profiles' && method === 'POST') {
      if (!profiles.includes(body.name)) profiles = [...profiles, body.name].sort();
      return {ok: true, status: 201,
        json: async () => ({name: body.name, content: JSON.parse(body.content), revision: 'rnew', builtin: false})};
    }
    if (url === '/cc-switch/profiles/update' && method === 'POST') {
      editRevision = 'r2'; editContent = JSON.parse(body.content);
      return response({name: body.name, content: editContent, revision: editRevision,
        builtin: false, affected_hosted: 1});
    }
    if (url.startsWith('/cc-switch/profiles/') && method === 'DELETE') {
      const name = decodeURIComponent(url.slice('/cc-switch/profiles/'.length));
      profiles = profiles.filter(item => item !== name);
      return response({ok: true, affected_hosted: 1});
    }
    if (url === '/cc-switch/global' && method === 'POST')
      return response({...statusObj(), backed_up: true,
        backup_path: '/home/me/.cc-switch/backups/settings.json.1.bak',
        retained: ['CUSTOM_KEEP'], message: '全局配置已写入', affected_hosted: 1});
    if (url === '/cc-switch/sync' && method === 'POST')
      return response({synced: ['glm'], preserved: ['mine'], changed: ['glm'], affected_hosted: 1, ...statusObj()});
    throw Error('unexpected fetch ' + method + ' ' + url);
  }, {confirm: msg => { confirms.push(msg); return true; }});
  b.run('navigate({profiles:true,project:null,session:null,new:false})');
  await flush(); await flush();
  assert.match(b.node('main').innerHTML, /id="profilespage"/);
  assert.match(b.node('profstate').innerHTML, /id="cctoken"[^>]*type="password"|type="password"[^>]*id="cctoken"/);
  assert.match(b.node('profstate').innerHTML, /id="ccurl"/);
  assert.match(b.node('profstate').innerHTML, /https:\/\/api\.anthropic\.com/);
  assert.match(b.node('profstate').innerHTML, /id="ccinit"/);
  assert.match(b.node('main').innerHTML, /id="ccbase"/);
  assert.match(b.node('ccbasebody').innerHTML, /id="ccbasetext"/);
  assert.match(b.node('ccbasebody').innerHTML, /id="ccbasesave"/);
  assert.match(b.node('ccbasebody').innerHTML, /__CC_SWITCH_KEEP__<\/code> 表示保留原值/);
  assert.match(b.node('ccbasebody').innerHTML, /id="ccbasesave"[^>]*disabled/);
  assert.equal(b.node('ccurl').value, 'https://api.anthropic.com');

  b.node('cctoken').value = 'sk-test-SECRET-123';
  b.node('ccurl').value = 'https://gateway.example/v1';
  await b.node('ccinit').click();
  await flush(); await flush(); await flush();
  const initCall = calls.find(item => item[0] === '/cc-switch/init');
  assert.deepEqual(initCall[2], {token: 'sk-test-SECRET-123', base_url: 'https://gateway.example/v1'});
  assert.equal(initCall[3]['Content-Type'], 'application/json');
  assert.equal(confirms.length, 0, '首次初始化无需二次确认');
  assert.doesNotMatch(b.node('profstate').innerHTML, /sk-test-SECRET-123/);
  assert.match(b.node('profstate').innerHTML, /已设置/);
  assert.match(b.node('profstate').innerHTML, /https:\/\/gateway\.example\/…/);
  assert.match(b.node('profstate').innerHTML, /id="cceditcred"/);
  assert.match(b.node('profstate').innerHTML, /已初始化/);

  // 已初始化后修改凭据：展开同一表单，window.confirm + confirm:true
  b.node('cceditcred').click();
  assert.match(b.node('profstate').innerHTML, /id="cctoken"/);
  assert.match(b.node('profstate').innerHTML, /保存凭据（替换）/);
  b.node('cctoken').value = 'sk-new-SECRET';
  b.node('ccurl').value = 'https://new.example/v1';
  await b.node('ccinit').click();
  await flush(); await flush();
  assert.equal(confirms.length, 1);
  assert.match(confirms[0], /修改凭据/);
  assert.match(confirms[0], /备份/);
  const initCalls = calls.filter(item => item[0] === '/cc-switch/init');
  assert.deepEqual(initCalls[1][2], {token: 'sk-new-SECRET', base_url: 'https://new.example/v1', confirm: true});
  assert.doesNotMatch(b.node('profstate').innerHTML, /sk-new-SECRET/);

  // 全局状态与 profile 列表摘要/标签/按钮
  assert.match(b.node('ccglobal').innerHTML, /global/);
  assert.match(b.node('ccglobal').innerHTML, /\/home\/me\/\.claude\/settings\.json/);
  assert.match(b.node('ccglobal').innerHTML, /glm-model/);
  assert.match(b.node('ccglobal').innerHTML, /https:\/\/gateway\.example\/…/);
  assert.match(b.node('ccglobal').innerHTML, /id="ccsync"/);
  const listHtml = b.node('ccprofiles').innerHTML;
  assert.match(listHtml, /data-cc-name="glm"[\s\S]*?内置[\s\S]*?默认模型 glm-default · 思考 high/);
  assert.match(listHtml, /data-cc-name="custom"[\s\S]*?自定义[\s\S]*?默认模型 custom-default/);
  assert.match(listHtml, /data-cc-edit="custom"/);
  assert.match(listHtml, /data-cc-global="glm"/);
  assert.match(listHtml, /data-cc-delete="glm" disabled/);
  assert.match(listHtml, /data-cc-delete="custom" >/);
  assert.ok(calls.some(item => item[0] === '/cc-switch/profile?name=glm'));
  assert.ok(calls.some(item => item[0] === '/cc-switch/profile?name=custom'));

  // base.json 加载与保存（带 revision）
  if (!b.run('profPage.baseLoaded')) {
    await b.node('ccbaseload').onclick();
    await flush();
  }
  assert.match(b.node('ccbaseload').onclick ? b.node('ccbasebody').innerHTML : '', /base\.json/);
  const baseText = JSON.stringify({env: {ANTHROPIC_MODEL: 'base-model-2'}});
  b.node('ccbasetext').value = baseText;
  await b.node('ccbasesave').onclick();
  await flush(); await flush();
  const basePost = calls.find(item => item[0] === '/cc-switch/base' && item[1] === 'POST');
  assert.deepEqual(basePost[2], {content: baseText, revision: 'b1'});
  assert.match(b.node('profstate').innerHTML, /base\.json 已保存/);
  assert.match(b.node('profstate').innerHTML, /1 个存活托管进程/);

  // 同步内置 profile
  await b.node('ccsync').onclick();
  await flush(); await flush();
  const syncCall = calls.find(item => item[0] === '/cc-switch/sync');
  assert.equal(syncCall[1], 'POST');
  assert.deepEqual(syncCall[2], {});
  assert.match(b.node('ccglobal').innerHTML, /写入\/更新 1 个（glm）/);
  assert.match(b.node('ccglobal').innerHTML, /保留 1 个（mine）/);
  assert.match(b.node('ccglobal').innerHTML, /影响 1 个存活托管进程/);

  // 编辑 profile：读取脱敏内容与 revision，保存带 revision
  const clickRow = dataset => b.node('ccprofiles').onclick({
    preventDefault(){},
    target: {closest: selector => selector.includes('data-cc-') ? {dataset} : null},
  });
  clickRow({ccEdit: 'custom'});
  await flush();
  assert.ok(calls.some(item => item[0] === '/cc-switch/profile/edit?name=custom'));
  assert.match(b.node('cceditor').innerHTML, /id="ccpedit"/);
  assert.match(b.node('cceditor').innerHTML, /__CC_SWITCH_KEEP__/);
  assert.equal(typeof b.node('ccpeditcancel').onclick, 'function');
  const edited = b.node('ccpedit').value.replace('custom-model', 'custom-model-2');
  b.node('ccpedit').value = edited;
  await b.node('ccpeditsave').onclick();
  await flush(); await flush();
  const updateCall = calls.find(item => item[0] === '/cc-switch/profiles/update');
  assert.deepEqual(updateCall[2], {name: 'custom', content: edited, revision: 'r1'});
  assert.equal(b.node('cceditor').innerHTML, '');
  assert.match(b.node('profstate').innerHTML, /已保存 profile：custom/);

  // 新建 profile
  b.node('ccnewprofile').click();
  assert.match(b.node('ccnewwrap').innerHTML, /id="ccpname"/);
  b.node('ccpname').value = 'fresh';
  b.node('ccpcontent').value = '{"model":"fresh-model"}';
  await b.node('ccpsave').onclick();
  await flush(); await flush();
  const createCall = calls.find(item => item[0] === '/cc-switch/profiles' && item[1] === 'POST');
  assert.deepEqual(createCall[2], {name: 'fresh', content: '{"model":"fresh-model"}'});
  assert.match(b.node('ccprofiles').innerHTML, /data-cc-name="fresh"/);

  // 设为全局：confirm 后 POST /cc-switch/global，显示备份路径与 retained
  clickRow({ccGlobal: 'glm'});
  await flush(); await flush();
  const globalCall = calls.find(item => item[0] === '/cc-switch/global');
  assert.deepEqual(globalCall[2], {profile: 'glm', confirm: true});
  assert.match(confirms.at(-1), /settings\.json/);
  assert.match(confirms.at(-1), /备份/);
  assert.match(b.node('ccglobal').innerHTML, /backups\/settings\.json\.1\.bak/);
  assert.match(b.node('ccglobal').innerHTML, /CUSTOM_KEEP/);
  assert.match(b.node('ccglobal').innerHTML, /1 个存活托管进程/);

  // 删除自定义 profile
  clickRow({ccDelete: 'custom'});
  await flush(); await flush();
  const deleteCall = calls.find(item => item[0].startsWith('/cc-switch/profiles/') && item[1] === 'DELETE');
  assert.equal(deleteCall[0], '/cc-switch/profiles/custom');
  assert.match(confirms.at(-1), /删除 profile：custom/);
  assert.doesNotMatch(b.node('ccprofiles').innerHTML, /data-cc-name="custom"/);
  assert.match(b.node('profstate').innerHTML, /已删除 profile：custom/);
});

test('列表页 cc-switch 面板：env 项目默认保存/清除与 local 应用', async () => {
  const requests = [];
  let projectProfile = 'glm', projectModel = 'm-project';
  const mkStatus = () => ({
    initialized: true, available: true, env_available: true, reason: null,
    token_set: true, base_url: 'https://api.example/…',
    profiles: ['glm', 'gpt'], builtin_profiles: ['glm'], model_options: [],
    current_profile: 'glm', target_cwd: '/p', target_path: '/p/.claude/settings.local.json',
    revision: 'r1',
    project_profile: projectProfile, project_model: projectModel,
    project_default_model: projectModel || (projectProfile === 'gpt' ? 'gpt-opus' : 'glm-opus'),
    project_default_effort: 'high',
    global_view: {scope: 'project-local', source_path: '/p/.claude/settings.local.json',
      profile: 'glm', model: null, base_url: null, token_set: false},
    default_model: null, default_effort: null,
  });
  const summaries = {
    glm: {name: 'glm', builtin: true, default_model: 'glm-opus', default_effort: 'high',
      model_options: [{name: 'Opus: glm-opus', model: 'glm-opus'}, {name: 'Sonnet: glm-sonnet', model: 'glm-sonnet'}]},
    gpt: {name: 'gpt', builtin: false, default_model: 'gpt-opus', default_effort: 'medium',
      model_options: [{name: 'Opus: gpt-opus', model: 'gpt-opus'}]},
  };
  const b = boot(async (url, opts = {}) => {
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push([url, method, body, opts.headers || {}]);
    if (url === '/cc-switch?cwd=%2Fp' && method === 'GET') return response(mkStatus());
    if (url.startsWith('/cc-switch/profile?')) {
      const name = decodeURIComponent(url.split('name=')[1]);
      return response(summaries[name]);
    }
    if (url === '/cc-switch/project' && method === 'POST') {
      const oldProfile = projectProfile;
      projectProfile = body.profile;
      projectModel = body.model;
      return response({project_profile: projectProfile, project_model: projectModel,
        affected_hosted: projectProfile !== oldProfile ? 1 : 0});
    }
    if (url === '/cc-switch/local' && method === 'POST') {
      return response({...mkStatus(), revision: 'r2', backed_up: true,
        backup_path: '/home/.cc-switch/backups/settings.local.json.1.bak',
        retained: ['KEEP_ME'], message: 'local 已写入'});
    }
    throw Error('unexpected fetch ' + method + ' ' + url);
  });
  b.context.window.confirm = () => true;
  b.run('sessions=[{id:"a",project:"/p"}]; view={project:"/p",session:null,new:false}; renderSessionList({cwd:"/p",sessions:sessions,out:0})');
  await b.run('loadCc("/p")');
  await flush();
  assert.match(b.node('main').innerHTML, /cc-switch 配置/);
  const bodyHtml = b.node('ccbody').innerHTML;
  assert.match(bodyHtml, /env 项目默认/);
  assert.match(bodyHtml, /不写项目文件/);
  assert.match(bodyHtml, /存活的托管进程需退出后重新托管/);
  assert.match(bodyHtml, /id="ccenvprofile"/);
  assert.match(bodyHtml, /id="ccenvmodel"/);
  assert.match(bodyHtml, /id="ccenvmodelcustom"/);
  assert.match(bodyHtml, /id="ccenvsave"/);
  assert.match(bodyHtml, /id="ccenvclear"/);
  assert.match(bodyHtml, /local 持久配置/);
  assert.match(bodyHtml, /id="ccapply"/);
  assert.match(bodyHtml, /打开配置管理/);
  const envProfile = b.node('ccenvprofile');
  assert.deepEqual(envProfile.options.map(o => [o.value, o.textContent]), [
    ['', '不指定（沿用已有 Claude 设置）'], ['glm', 'glm'], ['gpt', 'gpt'],
  ]);
  assert.equal(envProfile.value, 'glm');
  const envModel = b.node('ccenvmodel');
  assert.deepEqual(envModel.options.map(o => [o.value, o.textContent]), [
    ['', '跟随配置默认'], ['glm-opus', 'Opus: glm-opus'], ['glm-sonnet', 'Sonnet: glm-sonnet'], ['__custom__', '自定义 ID'],
  ]);
  assert.equal(envModel.value, '__custom__', '项目默认模型不在 profile 选项中时显示为自定义');
  assert.equal(b.node('ccenvmodelcustom').value, 'm-project');
  assert.equal(b.node('ccenvmodelcustom').hidden, false);

  // 切换配置：拉取该 profile 的摘要并换成它的模型选项
  envProfile.value = 'gpt';
  await envProfile.onchange();
  await flush();
  assert.ok(requests.some(([url]) => url === '/cc-switch/profile?name=gpt'));
  assert.deepEqual(b.node('ccenvmodel').options.map(o => [o.value, o.textContent]), [
    ['', '跟随配置默认'], ['gpt-opus', 'Opus: gpt-opus'], ['__custom__', '自定义 ID'],
  ]);
  assert.equal(b.node('ccenvmodel').value, '');
  b.node('ccenvmodel').value = 'gpt-opus';
  b.node('ccenvmodel').onchange();
  await b.node('ccenvsave').click();
  await flush(); await flush();
  const projectPost = requests.find(([url, method]) => url === '/cc-switch/project' && method === 'POST');
  assert.deepEqual(projectPost[2], {cwd: '/p', profile: 'gpt', model: 'gpt-opus'});
  assert.equal(projectPost[3]['Content-Type'], 'application/json');
  assert.match(b.node('ccbody').innerHTML, /项目默认已保存/);
  assert.match(b.node('ccbody').innerHTML, /1 个存活托管进程/);
  assert.equal(b.node('ccenvprofile').value, 'gpt');
  assert.equal(b.node('ccenvmodel').value, 'gpt-opus');

  // 清除项目默认
  await b.node('ccenvclear').click();
  await flush(); await flush();
  const clearPost = requests.filter(([url, method]) => url === '/cc-switch/project' && method === 'POST').at(-1);
  assert.deepEqual(clearPost[2], {cwd: '/p', profile: null, model: null});
  assert.match(b.node('ccbody').innerHTML, /已清除项目默认配置/);
  assert.equal(b.node('ccenvprofile').value, '');

  // 自定义模型 ID
  b.node('ccenvmodel').value = '__custom__';
  b.node('ccenvmodel').onchange();
  b.node('ccenvmodelcustom').value = 'custom-x';
  b.node('ccenvmodelcustom').oninput();
  await b.node('ccenvsave').click();
  await flush(); await flush();
  const customPost = requests.filter(([url, method]) => url === '/cc-switch/project' && method === 'POST').at(-1);
  assert.deepEqual(customPost[2], {cwd: '/p', profile: null, model: 'custom-x'});

  // local 应用契约不变，并显示 retained 提示
  let localWarning = '';
  b.context.window.confirm = text => (localWarning = text, true);
  await b.node('ccapply').click();
  await flush(); await flush();
  const localPost = requests.find(([url, method]) => url === '/cc-switch/local' && method === 'POST');
  assert.deepEqual(localPost[2], {cwd: '/p', profile: 'glm', confirm: true, revision: 'r1'});
  assert.match(localWarning, /整文件覆盖/);
  assert.match(localWarning, /备份/);
  assert.match(localWarning, /同目录/);
  assert.match(localWarning, /不.*重启/);
  assert.match(b.node('ccbody').innerHTML, /KEEP_ME/);

  // 未初始化：提示并跳转配置管理页
  const fresh = boot(async url => {
    if (url === '/cc-switch' || url.startsWith('/cc-switch?'))
      return response({initialized: false, available: true, env_available: false,
        reason: '尚未初始化', profiles: [], model_options: [],
        project_profile: null, project_model: null});
    throw Error('unexpected fetch ' + url);
  });
  fresh.run('sessions=[{id:"a",project:"/q"}]; view={project:"/q",session:null,new:false}; renderSessionList({cwd:"/q",sessions:sessions,out:0})');
  await fresh.run('loadCc("/q")');
  assert.match(fresh.node('ccbody').innerHTML, /尚未初始化 cc-switch/);
  assert.match(fresh.node('ccbody').innerHTML, /打开配置管理/);
  fresh.node('ccmanage').onclick();
  assert.equal(fresh.run('view.profiles'), true);
  assert.equal(fresh.location.pathname, '/profiles');
});

test('composer 配置下拉：会话覆盖保存/失败回滚与模型选项联动', async () => {
  const requests = [];
  let failProfilePost = true;
  const summaries = {
    glm: {name: 'glm', builtin: true, default_model: 'glm-opus', default_effort: 'high',
      model_options: [{name: 'GLM Opus', model: 'glm-opus'}, {name: 'GLM Sonnet', model: 'glm-sonnet'}]},
    gpt: {name: 'gpt', builtin: false, default_model: 'gpt-opus', default_effort: 'medium',
      model_options: [{name: 'GPT Opus', model: 'gpt-opus'}]},
  };
  const detail = () => ({
    id: 'sid', cwd: '/project', project: '/project', state: 'idle',
    selected_model: null, selected_profile: null, effective_profile: 'glm',
    effective_profile_missing: false, project_profile: 'glm', project_model: null,
    profile_default_model: 'glm-opus', profile_effort: 'high',
    default_model: 'glm-opus', default_effort: 'high', default_effort_known: true,
    tokens: {}, tool_uses: {}, user_msgs: 0, assistant_msgs: 0, subagents: [], tasks: [],
  });
  const b = boot(async (url, opts = {}) => {
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push([url, method, body]);
    if (url === '/sessions/sid' && method === 'GET') return response(detail());
    if (url.startsWith('/sessions/sid/messages')) return response({size: 1, total: 0, end: 0, start: 0, has_more: false, messages: []});
    if (url === '/sessions/sid/jobs') return response({session: 'sid', running: [], queued: [], recent: []});
    if (url === '/cc-switch?cwd=%2Fproject')
      return response({initialized: true, available: true, profiles: ['glm', 'gpt'], builtin_profiles: ['glm'],
        project_profile: 'glm', project_model: null, project_default_model: 'glm-opus',
        project_default_effort: 'high', default_model: null, default_effort: null, model_options: []});
    if (url.startsWith('/cc-switch/profile?')) {
      const name = decodeURIComponent(url.split('name=')[1]);
      return response(summaries[name]);
    }
    if (url === '/sessions/sid/model' && method === 'POST')
      return response({selected_model: body.model});
    if (url === '/sessions/sid/profile' && method === 'POST') {
      if (failProfilePost) return {ok: false, status: 409, json: async () => ({error: '会话正忙'})};
      return response({selected_profile: body.profile, effective_profile: body.profile,
        selected_model: null, needs_rehost: true});
    }
    throw Error('unexpected fetch ' + method + ' ' + url);
  });
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  await flush(); await flush();
  const profileSel = b.node('profilesel');
  assert.deepEqual(profileSel.options.map(o => [o.textContent, o.value]), [
    ['项目默认（glm）', 'default'], ['glm', 'profile:glm'], ['gpt', 'profile:gpt'],
  ]);
  assert.equal(profileSel.value, 'default');
  assert.equal(profileSel.disabled, false);
  assert.ok(b.node('modelsel').options.some(o => o.dataset && o.dataset.model === 'glm-opus'));

  // 先选一个 profile 档位模型，再切换配置失败：回滚配置并显示错误
  b.node('modelsel').value = 'profile:0';
  b.node('modelsel').onchange();
  await flush();
  assert.deepEqual(requests.filter(([url, method]) => url === '/sessions/sid/model' && method === 'POST').at(-1)[2],
    {model: 'glm-opus'});
  profileSel.value = 'profile:gpt';
  profileSel.onchange();
  await flush(); await flush();
  assert.deepEqual(requests.filter(([url, method]) => url === '/sessions/sid/profile' && method === 'POST').at(-1)[2],
    {profile: 'gpt'});
  assert.equal(b.node('profilesel').value, 'default', '失败后回滚到已确认配置');
  assert.match(b.node('modelst').textContent, /保存失败：会话正忙/);
  assert.match(b.node('sendst').textContent, /配置保存失败：会话正忙/);
  assert.equal(b.run('modelDraft("sid").value'), 'glm-opus', '配置保存失败不改模型选择');

  // 成功切换：清空模型覆盖并换新 profile 的模型选项
  failProfilePost = false;
  b.node('profilesel').value = 'profile:gpt';
  b.node('profilesel').onchange();
  await flush(); await flush(); await flush();
  assert.deepEqual(requests.filter(([url, method]) => url === '/sessions/sid/profile' && method === 'POST').at(-1)[2],
    {profile: 'gpt'});
  assert.equal(b.run('modelDraft("sid").value'), null, '切换配置后模型回到默认');
  assert.equal(b.node('modelsel').value, 'default');
  assert.ok(b.node('modelsel').options.some(o => o.dataset && o.dataset.model === 'gpt-opus'));
  assert.ok(requests.some(([url]) => url === '/cc-switch/profile?name=gpt'));
  assert.match(b.node('modelst').textContent, /已保存，退出后重新托管生效/);
  assert.equal(b.run('profileDraft("sid").value'), 'gpt');
});

test('新建会话配置下拉：草稿随 /new 与 /hosted 提交，模型不匹配则重置', async () => {
  const summaries = {
    glm: {name: 'glm', builtin: true, default_model: 'glm-opus', default_effort: 'high',
      model_options: [{name: 'GLM Opus', model: 'glm-opus'}, {name: 'GLM Sonnet', model: 'glm-sonnet'}]},
    gpt: {name: 'gpt', builtin: false, default_model: 'gpt-opus', default_effort: 'medium',
      model_options: [{name: 'GPT Opus', model: 'gpt-opus'}]},
  };
  for (const useHost of [false, true]) {
    const sent = [];
    const b = boot(async (url, opts = {}) => {
      if (url === '/cc-switch?cwd=%2Fproject')
        return response({initialized: true, available: true, profiles: ['glm', 'gpt'], builtin_profiles: ['glm'],
          project_profile: 'glm', project_model: null, project_default_model: 'glm-opus',
          project_default_effort: 'high', default_model: null, default_effort: null, model_options: []});
      if (url.startsWith('/cc-switch/profile?')) {
        const name = decodeURIComponent(url.split('name=')[1]);
        return response(summaries[name]);
      }
      if (url === '/cc-switch') return response({initialized: true, profiles: ['glm', 'gpt']});
      if (url === '/new' || (url === '/hosted' && opts.method === 'POST')) {
        sent.push([url, JSON.parse(opts.body)]);
        return {ok: true, status: 202, json: async () => ({job_id: 'j1', hosted_id: useHost ? 'h1' : undefined})};
      }
      if (url === '/jobs/j1') return response({status: 'done'});
      if (url === '/hosted/list') return response([]);
      throw Error('unexpected fetch ' + url);
    });
    b.context.setTimeout = fn => { fn(); return 1; };
    b.context.clearTimeout = () => {};
    b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
    await flush(); await flush();
    const profileSel = b.node('profilesel');
    assert.deepEqual(profileSel.options.map(o => [o.textContent, o.value]), [
      ['项目默认（glm）', 'default'], ['glm', 'profile:glm'], ['gpt', 'profile:gpt'],
    ]);
    assert.equal(profileSel.value, 'default');
    assert.ok(b.node('modelsel').options.some(o => o.dataset && o.dataset.model === 'glm-opus'));
    // 先选 glm 档位模型，再切配置到 gpt：不匹配的档位重置为「默认」
    b.node('modelsel').value = 'profile:0';
    b.node('modelsel').onchange();
    assert.equal(b.run('modelDraft("new:/project").value'), 'glm-opus');
    b.node('profilesel').value = 'profile:gpt';
    b.node('profilesel').onchange();
    await flush(); await flush();
    assert.equal(b.run('modelDraft("new:/project").value'), null);
    assert.equal(b.node('modelsel').value, 'default');
    assert.ok(b.node('modelsel').options.some(o => o.dataset && o.dataset.model === 'gpt-opus'));
    assert.equal(b.node('modelsel').options[0].textContent, '默认（gpt-opus）',
      '新建页切换配置后默认模型标签跟随该配置');
    assert.equal(b.run('profileDraft("new:/project").value'), 'gpt');
    assert.match(b.node('modelst').textContent, /随首次发送提交/);
    // 再选新 profile 的模型并发送
    b.node('modelsel').value = 'profile:0';
    b.node('modelsel').onchange();
    b.node('msgbox').value = 'hello';
    if (useHost) b.node('hostcb').checked = true;
    await b.node('sendbtn').onclick();
    await flush(); await flush();
    const target = useHost ? '/hosted' : '/new';
    const entry = sent.find(([url]) => url === target);
    assert.ok(entry, target + ' 已提交');
    assert.equal(entry[1].profile, 'gpt');
    assert.equal(entry[1].model, 'gpt-opus');
    assert.equal(entry[1].text, 'hello');
  }
  // 自定义模型草稿在切换配置后保留
  const b = boot(async url => {
    if (url === '/cc-switch?cwd=%2Fproject')
      return response({initialized: true, available: true, profiles: ['glm', 'gpt'], builtin_profiles: ['glm'],
        project_profile: 'glm', project_model: null, project_default_model: 'glm-opus',
        project_default_effort: 'high', default_model: null, default_effort: null, model_options: []});
    if (url.startsWith('/cc-switch/profile?')) {
      const name = decodeURIComponent(url.split('name=')[1]);
      return response(summaries[name]);
    }
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  await flush(); await flush();
  b.node('modelsel').value = 'custom';
  b.node('modelcustom').value = 'my-custom';
  b.node('modelcustom').oninput();
  b.node('profilesel').value = 'profile:gpt';
  b.node('profilesel').onchange();
  await flush(); await flush();
  assert.equal(b.run('modelDraft("new:/project").value'), 'my-custom');
  assert.equal(b.node('modelsel').value, 'custom');
  assert.equal(b.node('modelcustom').value, 'my-custom');
  assert.equal(b.node('modelcustom').hidden, false);
});

test('配置下拉默认项：项目默认未设置时新建页与会话页统一显示生效 profile', async () => {
  const ccPayload = {initialized: true, available: true, profiles: ['glm', 'gpt'], builtin_profiles: ['glm'],
    project_profile: null, project_model: null, default_profile: 'glm',
    project_default_model: null, project_default_effort: null, default_model: null, default_effort: null,
    model_options: []};
  const b = boot(async url => {
    if (url === '/cc-switch?cwd=%2Fproject') return response(ccPayload);
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={project:"/project",session:null,new:true}; renderNewSession({cwd:"/project"})');
  await flush(); await flush();
  assert.deepEqual(b.node('profilesel').options.map(o => [o.textContent, o.value]), [
    ['项目默认（glm）', 'default'], ['glm', 'profile:glm'], ['gpt', 'profile:gpt'],
  ]);

  const detail = {
    id: 'sid', cwd: '/project', project: '/project', state: 'idle',
    selected_model: null, selected_profile: null, effective_profile: null,
    effective_profile_missing: false, project_profile: null, project_model: null,
    default_profile: 'glm', profile_default_model: null, profile_effort: null,
    default_model: null, default_effort: null, default_effort_known: false,
    active_model: null, commands: [], tokens: {}, tool_uses: {}, user_msgs: 0,
    assistant_msgs: 0, subagents: [], tasks: [],
  };
  const s = boot(async (url, opts = {}) => {
    const method = opts.method || 'GET';
    if (url === '/sessions/sid' && method === 'GET') return response(detail);
    if (url.startsWith('/sessions/sid/messages')) return response({size: 1, total: 0, end: 0, start: 0, has_more: false, messages: []});
    if (url === '/sessions/sid/jobs') return response({session: 'sid', running: [], queued: [], recent: []});
    if (url === '/cc-switch?cwd=%2Fproject') return response(ccPayload);
    throw Error('unexpected fetch ' + method + ' ' + url);
  });
  s.context.setTimeout = () => 0;
  s.context.clearTimeout = () => {};
  s.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  await flush(); await flush();
  assert.deepEqual(s.node('profilesel').options.map(o => [o.textContent, o.value]), [
    ['项目默认（glm）', 'default'], ['glm', 'profile:glm'], ['gpt', 'profile:gpt'],
  ]);
});

test('详情轮询切换生效配置刷新模型选项与默认标签，不覆盖已改草稿', async () => {
  const requests = [];
  const b = boot(async url => {
    requests.push(url);
    if (url === '/cc-switch/profile?name=gpt')
      return response({name: 'gpt', builtin: false, default_model: 'gpt-opus', default_effort: 'medium',
        model_options: [{name: 'GPT Opus', model: 'gpt-opus'}]});
    if (url === '/cc-switch/profile?name=missing')
      return {ok: false, status: 400, json: async () => ({error: 'cc-switch profile 不存在或不可用：missing'})};
    if (url.startsWith('/cc-switch?'))
      return response({initialized: true, profiles: ['glm', 'gpt'], project_profile: 'glm', model_options: []});
    throw Error('unexpected fetch ' + url);
  });
  b.run('view={project:"/p",session:"sid",new:false}; curPanel={type:"conv",key:"sid"}; convState.id="sid";');
  b.node('modelsel').options = [{value: 'default', dataset: {kind: 'default'}}, {value: 'custom', dataset: {kind: 'custom'}}];
  b.node('effortsel').options = [{value: 'default'}, {value: 'high'}, {value: 'medium'}];
  b.run('bindModel("sid", null); bindProfile("sid", null);');
  b.node('modelsel').value = 'custom';
  b.node('modelcustom').value = 'my-custom';
  b.node('modelcustom').oninput();
  b.run('profileDraft("sid").touched = true; profileDraft("sid").value = "gpt";');
  const base = {id: 'sid', cwd: '/p', state: 'idle', selected_profile: null,
    project_profile: 'glm', project_model: null, effective_profile: 'glm', effective_profile_missing: false,
    profile_default_model: 'glm-opus', profile_effort: 'high',
    default_model: 'glm-opus', default_effort: 'high', default_effort_known: true,
    tokens: {}, tool_uses: {}, subagents: [], tasks: []};
  b.run(`applySessionDetail(${JSON.stringify(base)})`);
  assert.equal(b.node('modelsel').options[0].textContent, '默认（glm-opus）');
  assert.equal(b.node('effortsel').options[0].textContent, '默认（high）');
  assert.equal(b.node('profilesel').options[0].textContent, '项目默认（glm）');

  const before = requests.length;
  b.run(`applySessionDetail(${JSON.stringify({...base, selected_profile: 'glm', project_profile: 'gpt',
    effective_profile: 'gpt', profile_default_model: 'gpt-opus', profile_effort: 'medium',
    default_model: 'gpt-opus', default_effort: 'medium', default_effort_known: true})})`);
  await flush(); await flush();
  assert.ok(requests.slice(before).includes('/cc-switch/profile?name=gpt'));
  assert.equal(b.node('modelsel').options[0].textContent, '默认（gpt-opus）');
  assert.equal(b.node('effortsel').options[0].textContent, '默认（medium）');
  assert.equal(b.node('profilesel').options[0].textContent, '项目默认（gpt）');
  assert.ok(b.node('modelsel').options.some(o => o.dataset && o.dataset.model === 'gpt-opus'));
  assert.equal(b.run('modelDraft("sid").value'), 'my-custom', '已改的模型草稿不被覆盖');
  assert.equal(b.node('modelcustom').value, 'my-custom');
  assert.equal(b.node('modelsel').value, 'custom');
  assert.equal(b.run('profileDraft("sid").value'), 'gpt', '已改的配置草稿不被详情覆盖');

  b.run(`applySessionDetail(${JSON.stringify({...base, project_profile: 'missing',
    effective_profile: 'missing', effective_profile_missing: true,
    default_model: null, default_effort: null, default_effort_known: false})})`);
  await flush();
  assert.match(b.node('modelst').textContent, /cc-switch profile 不存在或不可用：missing/);
  // 缺失 profile 仍允许在会话页切换回项目默认或其它现有配置
  b.run('composerCcState("sid").profiles = ["glm", "gpt"]; composerCcState("sid").initialized = true; updateProfileSelect("sid");');
  assert.equal(b.node('profilesel').disabled, false, '缺失 profile 不应禁用配置下拉');
  assert.ok(b.node('profilesel').options.some(o => o.value === 'profile:gpt'));
  assert.ok(b.node('profilesel').options.some(o => o.value === 'default'));
});

test('配置类瞬时提示几秒后回落为任务状态', () => {
 const b=boot();
 const timers=[];
 b.context.setTimeout=(fn,ms)=>{ timers.push(fn); return timers.length; };
 b.run('curPanel={type:"conv",key:"a"}; sendJobs.a={status:"done",finishedAt:Date.now()};'
     + 'flashSendSt("a","审批模式已更新")');
 assert.equal(b.node('sendst').textContent,'审批模式已更新');
 timers[0]();
 assert.equal(b.node('sendst').textContent,'已完成');
});

test('CSS 防回归：顶部区限高滚动、发送状态浮动不占布局', () => {
 assert.match(html, /\.conv-top\{[^}]*max-height:60vh[^}]*overflow-y:auto/);
 assert.match(html, /\.composer-status\{[^}]*position:absolute[^}]*bottom:calc\(100% \+ 8px\)/);
 assert.match(html, /\.composer-status:empty\{display:none\}/);
});

test('队列浮层只能点击 chip 展开，悬停/聚焦不再自动打开', () => {
 const b=boot();
 b.run('view={project:"/p",session:"a",new:false}; curPanel={type:"conv",key:"a"};'
     + 'queueState("a").snapshot={session:"a",running:[{id:"r",status:"running",text:"x"}],queued:[],recent:[]};'
     + 'renderQueue("a")');
 const main=b.node('main');
 assert.equal((main.listeners.mouseover||[]).length,0,'不应再监听 mouseover');
 assert.equal((main.listeners.mouseout||[]).length,0,'不应再监听 mouseout');
 assert.equal((main.listeners.focusin||[]).length,0,'不应再监听 focusin');
 const event={type:'click',target:{closest:sel=>sel==='.queue-chip'?b.node('queue'):null},
              preventDefault(){},stopPropagation(){}};
 main.dispatchEvent(event);
 assert.equal(b.node('queuepop').hidden,false,'点击 chip 应展开');
 main.dispatchEvent(event);
 assert.equal(b.node('queuepop').hidden,true,'再次点击应收起');
});

test('队列：独立容器事实快照、FIFO/待派发、取消权限、最近折叠与GET失败保留', async () => {
 let mode='ok'; const b=boot(async url=>{
   if(url==='/sessions/a/jobs'){
     if(mode==='error') throw Error('offline');
     if(mode==='empty') return response({session:'a',running:[],queued:[],recent:[]});
     return response({session:'a',running:[{id:'r',status:'running',text:'<执行>',requested_model:null,created_at:1,cancellable:false}],queued:[{id:'q',status:'queued',text:'排队',position:1,cancellable:true},{id:'p',status:'queued',text:'发布前',position:null,cancellable:false}],recent:[{id:'done',status:'cancelled',text:'已取消内容'}]});
   } return frontendFetch(url);
 });
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}');
 await b.run('loadQueue("a")');
 assert.equal(b.node('queue').hidden,false,'有执行/等待时摘要 chip 可见');
 const markup=b.node('queue').innerHTML;
 assert.match(markup,/queue-summary/); assert.match(markup,/执行中 1/); assert.match(markup,/等待 2/);
 // 详情浮层挂在 body 顶层的 #queuepop，chip 里只有摘要
 b.run('showQueuePop("a","pinned")');
 const pop=b.node('queuepop').innerHTML;
 assert.match(pop,/&lt;执行&gt;/); assert.match(pop,/默认/); assert.match(pop,/待派发/); assert.match(pop,/最近结束/);
 assert.match(pop,/data-cancel-job="q"/); assert.doesNotMatch(pop,/data-cancel-job="r"|data-cancel-job="p"/);
 assert.match(pop,/data-dkey="queue:a:recent"/);
 assert.doesNotMatch(markup,/data-cancel-job/);
 mode='error'; await b.run('loadQueue("a")');
 assert.match(b.node('queue').innerHTML,/队列查询失败/); assert.match(b.node('queuepop').innerHTML,/offline/);
 assert.match(b.node('queuepop').innerHTML,/排队/,'GET 失败保留上次快照');
 mode='empty'; await b.run('loadQueue("a")');
 assert.equal(b.node('queue').hidden,true,'空闲且无错误/通知时摘要行隐藏');
 assert.equal(b.node('queuepop').hidden,true,'摘要隐藏时浮层一并收起');
 assert.match(b.run('composerHtml("conv",{})'),/中断并清空队列/);
});

test('队列：取消使旧GET失效，409不假取消，路由和generation保护面板', async () => {
 const waiting=[]; let conflict=false;
 const b=boot(async(url,opts={})=>{
   if(opts.method==='POST') return conflict?{ok:false,status:409,json:async()=>({error:'claimed'})}:response({id:'q',status:'cancelled'});
   if(url.endsWith('/jobs')) return new Promise(resolve=>waiting.push({url,resolve}));
   return frontendFetch(url);
 });
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}');
 b.run('renderConversation=()=>{}');
 const old=b.run('loadQueue("a")');
 const cancel=b.run('cancelQueueJob("a","q")'); await flush();
 assert.equal(waiting.length,2);
 waiting[1].resolve(response({session:'a',running:[],queued:[],recent:[{id:'q',status:'cancelled',text:'取消成功'}]})); await cancel;
 waiting[0].resolve(response({session:'a',running:[],queued:[{id:'q',text:'旧队列',cancellable:true}],recent:[]})); await old;
 assert.doesNotMatch(b.node('queue').innerHTML,/旧队列/);
 conflict=true; const failed=b.run('cancelQueueJob("a","r")'); await flush();
 waiting[2].resolve(response({session:'a',running:[{id:'r',text:'执行中',status:'running'}],queued:[],recent:[]})); await failed;
 assert.match(b.node('queue').innerHTML,/已开始执行，未取消/); assert.match(b.node('queue').innerHTML,/执行中/);
 const left=b.run('loadQueue("a")'); b.run('navigate({pending:true})'); const writes=b.node('queue').htmlWrites;
 waiting[3].resolve(response({session:'a',running:[],queued:[{id:'x',text:'不得跨页'}],recent:[]})); await left;
 assert.equal(b.node('queue').htmlWrites,writes);
});

test('发送所有权：旧任务查询异常不能盖新sending，同文旧终态不能清新回显', async () => {
 for(const result of ['done','failed','error']){
   const posts=[], polls=[];
   const b=boot((url,opts={})=>{
     if(url.endsWith('/message')) return new Promise(r=>posts.push(r));
     if(url.startsWith('/jobs/')) return new Promise((resolve,reject)=>polls.push({resolve,reject}));
     return frontendFetch(url);
   });
   b.context.setTimeout=callback=>{callback();return 1;};
   b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{hosted:true,hosted_id:"h"})');
   typeDraft(b,'same'); const first=b.node('sendbtn').onclick(); posts[0]({ok:true,status:202,json:async()=>({job_id:'j1'})}); await flush();
   typeDraft(b,'same'); const second=b.node('sendbtn').onclick();
   if(result==='error') polls[0].reject(Error('offline')); else polls[0].resolve(response({status:result,error:'old failed'}));
   await first; assert.equal(b.run('sendJobs.a.status'),'sending');
   posts[1]({ok:true,status:202,json:async()=>({job_id:'j2'})}); await flush();
   assert.equal(b.run('pendingEcho.a.jobId'),'j2'); assert.equal(b.run('pendingEcho.a.failed'),undefined);
   polls[1].resolve(response({status:'done'})); await second;
 }
});

test('发送所有权：历史同文不能提前清回显，分页shift仅挪动提交后窗口', () => {
 const b=boot();
 b.run('convState={id:"a",start:0,cursor:2,msgs:[{role:"user",parts:[{type:"text",text:"same"}]},{role:"assistant",parts:[]}],total:2}; pendingEcho.a={text:"same",token:1,after:2}; renderConvList()');
 assert.equal(b.run('pendingEcho.a.text'),'same');
 b.run('convState.msgs.push({role:"user",parts:[{type:"text",text:"same"}]}); convState.total=3; renderConvList()');
 assert.equal(b.run('pendingEcho.a'),undefined);
});


test('发送所有权：新建sid迁移后首轮失败不覆盖后续发送与同文回显', async () => {
 const polls=[]; let post=0;
 const b=boot(async(url,opts={})=>{
   if(url==='/hosted' && opts.method==='POST') return {ok:true,status:202,json:async()=>({job_id:'first',hosted_id:'h'})};
   if(url==='/hosted/list') return response([{hosted_id:'h',session_id:'created'}]);
   if(url==='/jobs/first') { if(!post++) return response({status:'running'}); return new Promise(r=>polls.push(r)); }
   if(url==='/sessions/created/message') return {ok:true,status:202,json:async()=>({job_id:'next'})};
   if(url==='/jobs/next') return new Promise(r=>polls.push(r));
   return frontendFetch(url);
 });
 b.context.setTimeout=fn=>{fn();return 1;};
 b.run('sessions=[{id:"a",project:"/p"}]; navigate({project:"/p",new:true})');
 b.node('hostcb').checked=true; typeDraft(b,'same'); const first=b.node('sendbtn').onclick(); await flush();
 assert.equal(b.run('view.session'),'created');
 b.run('bindSendBox("created",{hosted:true,hosted_id:"h"})'); typeDraft(b,'same'); const next=b.node('sendbtn').onclick(); await flush();
 assert.equal(b.run('sendJobs.created.jobId'),'next');
 polls[0](response({status:'failed',error:'first failed'})); await first;
 assert.equal(b.run('sendJobs.created.jobId'),'next'); assert.equal(b.run('pendingEcho.created.failed'),undefined);
 polls[1](response({status:'done'})); await next;
});


test('管理：卡片动作拦导航，归档确认不触发interrupt，失败不伪成功，详情保留恢复', async () => {
 const requests=[]; let fail=true; let warning='';
 const b=boot(async(url,opts={})=>{
   if(url.endsWith('/metadata')){requests.push([url,JSON.parse(opts.body)]); return fail?{ok:false,status:500,json:async()=>({error:'disk'})}:response({id:'a',archived:true,pinned:false,alias:null,metadata_revision:2});}
   return frontendFetch(url);
 });
 b.context.window.confirm=text=>{warning=text;return true;};
 b.run('sessions=[{id:"a",project:"/p",title:"标题",state:"working",hosted_queued:2}]; navigate({project:"/p",session:null})');
 const writes=b.node('main').htmlWrites, scope=b.node('sessionscope');
 let stopped=false;
 b.node('main').dispatchEvent({type:'click',preventDefault(){},stopPropagation(){stopped=true;},target:{closest:selector=>selector==='[data-meta]'?{dataset:{sid:'a',meta:'archive'}}:selector==='.scard'?{dataset:{id:'a'}}:null}});
 await flush(); assert.equal(stopped,true); assert.equal(b.run('view.session'),null); assert.match(warning,/不会停止执行/); assert.match(warning,/不会清空/);
 assert.equal(b.run('sessions[0].archived'),undefined); assert.equal(b.node('main').htmlWrites,writes); assert.equal(b.node('sessionscope'),scope);
 fail=false; await b.run('metadataAction("a","archive")');
 assert.equal(b.run('sessions[0].archived'),true); assert.ok(requests.every(([url])=>url.endsWith('/metadata')));
 b.run('navigate({project:"/p",session:"a"})'); await flush();
 assert.equal(b.run('view.session'),'a');
 assert.doesNotMatch(b.node('main').innerHTML,/metadataactions|aliasinput/, '会话页不再渲染置顶/归档/别名');
 const panelWrites=b.node('main').htmlWrites; typeDraft(b,'keep composer');
 b.run('applySessionDetail({id:"a",title:"原标题",alias:"<新标题>",archived:true,metadata_revision:3,state:"idle"})');
 assert.equal(b.node('detailtitle').textContent,'<新标题>'); assert.equal(b.node('msgbox').value,'keep composer'); assert.equal(b.node('main').htmlWrites,panelWrites);
 b.run('listConditions("/p").scope="all"; navigate({project:"/p",session:null})'); await flush();
 assert.match(b.node('sessioncards').innerHTML,/恢复/, '归档操作保留在外层列表页');
});

test('待处理：进入与前后退保留草稿，snapshot清零退出项目条件并保留入口', async () => {
 const b=boot(frontendFetch);
 b.run('sessions=[{id:"a",project:"/p",pending_interactions:1}]; navigate({project:"/p",session:"a"})'); await flush(); typeDraft(b,'unsent');
 b.node('pendingbadge').click(); assert.equal(b.run('view.pending'),true); assert.equal(b.run('messageDrafts.get("a").text'),'unsent');
 b.location.pathname='/p/p/s/a'; b.run('onPopState()'); await flush(); assert.equal(b.node('msgbox').value,'unsent');
 b.location.pathname='/pending'; b.run('onPopState()');
 b.run('onGlobalSse({data:JSON.stringify({type:"snapshot",seq:1,data:{sessions:[{id:"a",project:"/p",pending_interactions:0,archived:true}]}})})');
 assert.match(b.node('main').innerHTML,/暂无待处理事项/); assert.equal(b.location.pathname,'/pending');
});

test('队列：新事件仅安排GET且snapshot对账不改未读，子代理不写元数据或队列', async () => {
 const requests=[]; const b=boot(async(url,opts={})=>{requests.push([url,opts.method]); return frontendFetch(url);});
 b.run('const refresh=[]; scheduleListRefresh=()=>refresh.push("list"); scheduleConvRefresh=sid=>refresh.push(sid); sendJobs.a={token:1,status:"running"}; onGlobalSse({data:JSON.stringify({type:"queue_changed",seq:1,session:"a",data:{status:"done"}})})');
 assert.equal(b.run('sendJobs.a.status'),'running'); assert.equal(b.run('refresh.join()'),'list,a'); assert.equal(b.run('unreadSessions.size'),0);
 assert.equal(b.run('SSE_TYPES.includes("queue_changed") && SSE_TYPES.includes("session_metadata_changed")'),true);
 await b.run('saveMetadata("parent::agent-x",{pinned:true}); loadQueue("parent::agent-x"); cancelQueueJob("parent::agent-x","j")');
 assert.equal(requests.length,0);
});

test('发送所有权：当前job查询失败仅未知，HTTP失败不当执行失败且保留回显', async () => {
 for(const kind of ['throw','http']){
  const b=boot(async url=>{
    if(url.endsWith('/message')) return {ok:true,status:202,json:async()=>({job_id:'j'})};
    if(url==='/jobs/j'){if(kind==='throw') throw Error('offline'); return {ok:false,status:503,json:async()=>({error:'unavailable'})};}
    return frontendFetch(url);
  }); b.context.setTimeout=fn=>{fn();return 1;};
  b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{hosted:true,hosted_id:"h"})'); typeDraft(b,'still running'); await b.node('sendbtn').onclick();
  assert.equal(b.run('sendJobs.a.status'),'unknown'); assert.equal(b.run('pendingEcho.a.failed'),undefined); assert.match(b.node('sendst').textContent,/任务可能仍在执行/);
 }
});

test('发送所有权：已观察total之外才是提交后窗口，早先同文时间戳不误对账', () => {
 const b=boot(); b.run('convState={id:"a",cursor:5,total:10,start:0,msgs:[]}; const e=submissionEcho("a","same",1,"j")');
 assert.equal(b.run('e.after'),10);
 // 水位之前已经观察到的同文消息不算本次提交：回显保留，直到水位之后的新消息出现
 b.run('convState={id:"a",start:0,msgs:[{role:"user",ts:1,parts:[{type:"text",text:"same"}]}],total:1}; pendingEcho.a={token:1,after:1}; renderConvList()');
 assert.equal(b.run('pendingEcho.a.token'),1);
 b.run('convState.msgs.push({role:"user",ts:2,parts:[{type:"text",text:"same"}]}); convState.total=2; renderConvList()');
 assert.equal(b.run('pendingEcho.a'),undefined);
});


test('发送所有权：同文连续提交后首条转录只消费首条回显，不提前消费第二条', async () => {
 const posts=[], polls=[];
 const b=boot((url,opts={})=>{
  if(url.endsWith('/message')) return new Promise(r=>posts.push(r));
  if(url.startsWith('/jobs/')) return new Promise(r=>polls.push(r));
  return frontendFetch(url);
 }); b.context.setTimeout=fn=>{fn();return 1;};
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],start:0,cursor:0,total:0}; bindSendBox("a",{hosted:true,hosted_id:"h"})');
 typeDraft(b,'same'); const first=b.node('sendbtn').onclick(); posts[0]({ok:true,status:202,json:async()=>({job_id:'first'})}); await flush();
 typeDraft(b,'same'); const second=b.node('sendbtn').onclick(); posts[1]({ok:true,status:202,json:async()=>({job_id:'second'})}); await flush();
 b.run('convState.msgs=[{role:"user",ts:Date.now()/1000+1,parts:[{type:"text",text:"same"}]}]; convState.total=1; renderConvList()');
 assert.equal(b.run('pendingEcho.a?.jobId'),'second');
 b.run('convState.msgs.push({role:"user",ts:Date.now()/1000+2,parts:[{type:"text",text:"same"}]}); convState.total=2; renderConvList()');
 assert.equal(b.run('pendingEcho.a'),undefined);
 polls[0](response({status:'done'})); polls[1](response({status:'done'})); await first; await second;
});

test('队列：按返回终态判断撤回，不把已完成任务改成已取消', async () => {
  for(const status of ['done', 'cancelled']){
    const b=boot(async url => url.endsWith('/cancel')
      ? response({id:'j',status,error:status==='cancelled'?'已中断':null}) : frontendFetch(url));
    b.run('sendJobs.a={token:1,jobId:"j",status:"queued"}');
    await b.run('cancelQueueJob("a","j")');
    assert.equal(b.run('sendJobs.a.status'), status==='done'?'queued':'cancelled');
    assert.equal(b.run('queueState("a").notice')==='已取消', status==='cancelled');
  }
});

test('队列：取消当前最新项后旧单job响应不得恢复running或残留回显DOM', async () => {
 let pollResolve;
 const b=boot(async(url,opts={})=>{
  if(url.endsWith('/message')) return {ok:true,status:202,json:async()=>({job_id:'j'})};
  if(url==='/jobs/j') return new Promise(r=>pollResolve=r);
  if(url.endsWith('/cancel')) return response({id:'j',status:'cancelled'});
  return frontendFetch(url);
 }); b.context.setTimeout=fn=>{fn();return 1;};
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],start:0,cursor:0,total:0}; bindSendBox("a",{hosted:true,hosted_id:"h"})');
 typeDraft(b,'cancel me'); const send=b.node('sendbtn').onclick(); await flush();
 await b.run('cancelQueueJob("a","j")');
 assert.equal(b.run('sendJobs.a.status'),'cancelled'); assert.doesNotMatch(b.node('conv').innerHTML,/cancel me/);
 pollResolve(response({status:'running'})); await send;
 assert.equal(b.run('sendJobs.a.status'),'cancelled');
});


test('队列：取消旧同文等待项后新回显仍能由自己转录对账，分页前插不误认历史', async () => {
 const b=boot(async(url,opts={})=>{
   if(url.endsWith('/cancel')) return response({id:'old',status:'cancelled'});
   if(url.includes('?before=')) return response({start:0,total:4,size:4,shift:2,has_more:false,messages:[{role:'user',parts:[{type:'text',text:'same'}]},{role:'assistant',parts:[]}]});
   return frontendFetch(url);
 });
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",start:0,total:0,cursor:0,msgs:[],hasMore:true}; pendingEcho.a={token:2,jobId:"new",text:"same",after:0,previous:{token:1,jobId:"old",text:"same",after:0}}; sendJobs.a={token:2,jobId:"new",text:"same",status:"queued"}');
 await b.run('cancelQueueJob("a","old")');
 b.run('convState.msgs=[{role:"user",parts:[{type:"text",text:"same"}]}]; convState.total=1; renderConvList()');
 assert.equal(b.run('pendingEcho.a'),undefined); assert.equal(b.run('sendJobs.a.jobId'),'new');
 b.run('convState={id:"a",start:0,total:2,cursor:2,msgs:[{role:"assistant",parts:[]},{role:"assistant",parts:[]}],hasMore:true}; pendingEcho.a={token:3,jobId:"shift",text:"same",after:2}');
 await b.run('loadEarlier()'); assert.equal(b.run('pendingEcho.a.after'),4);
 b.run('renderConvList()'); assert.equal(b.run('pendingEcho.a.jobId'),'shift');
 b.run('convState.msgs.push({role:"user",parts:[{type:"text",text:"same"}]}); renderConvList()'); assert.equal(b.run('pendingEcho.a'),undefined);
});

test('图片消息与工具结果渲染受控 data URL', () => {
 const b=boot();
 const image='{type:"image",media_type:"image/png",data:"aW1hZ2U="}';
 const html=b.run(`convHtml([{role:"user",parts:[${image}]},{role:"tool",parts:[{type:"tool_result",kind:"image",images:[${image}]}]}])`);
 assert.equal((html.match(/<img class="msg-image"/g)||[]).length,2);
 assert.match(html,/src="data:image\/png;base64,aW1hZ2U="/);
 assert.equal(b.run('imageHtml({media_type:"image/svg+xml",data:"x"})'),'');
 assert.equal(b.run(`echoVisible([{role:"user",parts:[${image}]}],{text:"",images:[{data:"x"}]})`),false);
 const sig=b.run('convGroupSig({role:"user",ts:1,parts:[{type:"image",image_id:"hash-1",media_type:"image/png",data:"aW1hZ2U="}]})');
 assert.doesNotMatch(sig,/aW1hZ2U=/); assert.match(sig,/hash-1/);
 assert.notEqual(b.run('convGroupSig({role:"user",parts:[{type:"image",image_id:"hash-2",data:"aW1hZ2U="}]})'),sig);
 assert.match(b.run('convGroupSig({role:"user",parts:[{type:"image",data:"legacy"}]})'),/legacy/);
});

test('输入框粘贴图片进入独立附件草稿', async () => {
 const b=boot();
 b.context.FileReader=class {readAsDataURL(){this.result='data:image/png;base64,aW1hZ2U=';this.onload();}};
 b.run('bindSendBox("a",{})');
 const event={type:'paste',clipboardData:{files:[{type:'image/png',name:'x.png',size:5}]},preventDefault(){this.prevented=true;}};
 b.node('msgbox').dispatchEvent(event); await flush();
 assert.equal(event.prevented,true);
 assert.equal(b.run('imageDraft("a").items.length'),1);
 assert.equal(b.run('imageDraft("b").items.length'),0);
 assert.match(b.node('imagedrafts').innerHTML,/data:image\/png;base64/);
});

test('纯图片发送提交 images，202 后只清理已提交版本', async () => {
 let body;
 const b=boot(async(url,opts={})=>{
   if(url.endsWith('/message')){body=JSON.parse(opts.body);return {ok:true,status:202,json:async()=>({job_id:'j'})};}
   if(url==='/jobs/j') return response({status:'done'});
   return frontendFetch(url);
 }); b.context.setTimeout=fn=>{fn();return 1;};
 b.run('view={project:"/p",session:"a"};curPanel={type:"conv",key:"a"};bindSendBox("a",{});'+
   'imageDraft("a").items=[{media_type:"image/png",data:"aW1hZ2U=",name:"x",size:5}];imageDraft("a").version=2;');
 await b.node('sendbtn').onclick();
 assert.equal(body.text,''); assert.equal(body.images[0].data,'aW1hZ2U=');
 assert.equal(b.run('imageDraft("a").items.length'),0);
});

test('附件读取按草稿串行，pending 禁发且并发不突破数量限制', async () => {
 const readers=[]; const b=boot();
 b.context.FileReader=class {constructor(){readers.push(this);} readAsDataURL(){}};
 b.run('view={project:"/p",session:"a"};curPanel={type:"conv",key:"a"};bindSendBox("a",{});'+
   'imageDraft("a").items=Array.from({length:6},(_,i)=>({media_type:"image/png",data:"old"+i,size:1}));');
 const file=name=>({type:'image/png',name,size:1});
 b.context.files=[file('a'),file('b')]; b.context.more=[file('c'),file('d')];
 const first=b.run('addImageFiles("a",files)');
 const second=b.run('addImageFiles("a",more)');
 await flush();
 assert.equal(readers.length,1); assert.equal(b.node('sendbtn').disabled,true);
 readers[0].result='data:image/png;base64,QQ=='; readers[0].onload(); await flush();
 assert.equal(readers.length,2);
 readers[1].result='data:image/png;base64,Qg=='; readers[1].onload();
 await first; await second; await flush();
 assert.equal(readers.length,2,'达到上限后第二批不应再读取文件');
 assert.equal(b.run('imageDraft("a").items.length'),8);
 assert.equal(b.run('imageDraft("a").pending'),0);
 assert.equal(b.node('sendbtn').disabled,false);
 assert.match(b.node('sendst').textContent,/最多发送 8 张/);
});

test('新建 SID 迁移只携带 202 前追加的未提交图片', async () => {
 const posts=[],polls=[]; const b=boot((url,opts={})=>{
   if(url==='/new') return new Promise(r=>posts.push(r));
   if(url==='/jobs/j') return new Promise(r=>polls.push(r));
   return frontendFetch(url);
 }); b.context.setTimeout=fn=>{fn();return 1;};
 b.run('sessions=[{id:"created",project:"/p"}];navigate({project:"/p",new:true});');
 typeDraft(b,'first');
 b.run('imageDraft("new:/p").items=[{media_type:"image/png",data:"QQ==",name:"sent",size:1}];');
 const pending=b.node('sendbtn').onclick(); await flush();
 b.run('const d=imageDraft("new:/p");d.items.push({media_type:"image/png",data:"Qg==",name:"next",size:1});d.version++;');
 posts.shift()({ok:true,status:202,json:async()=>({job_id:'j'})}); await flush();
 assert.equal(b.run('imageDraft("new:/p").items.map(x=>x.data).join()'),'Qg==');
 polls.shift()(response({status:'running',result_session_id:'created'})); await flush();
 assert.equal(b.run('view.session'),'created');
 assert.equal(b.run('imageDraft("new:/p").items.length'),0);
 assert.equal(b.run('imageDraft("created").items.map(x=>x.data).join()'),'Qg==');
 polls.shift()(response({status:'done',session:'created'})); await pending;
});

test('202 按附件身份清理，删除旧图不会留下已提交副本', () => {
 const b=boot();
 b.run('imageDraft("a").items=['+
   '{media_type:"image/png",data:"A",size:1},{media_type:"image/png",data:"B",size:1}];'+
   'submittedImages=captureImageDraft("a");'+
   'imageDraft("a").items.push({media_type:"image/png",data:"C",size:1});'+
   'imageDraft("a").items.shift();clearSubmittedImages(submittedImages);');
 assert.equal(b.run('imageDraft("a").items.map(x=>x.data).join()'),'C');
});

test('图文混合粘贴保留文本默认行为并添加图片', async () => {
 const b=boot();
 b.context.FileReader=class {readAsDataURL(){this.result='data:image/png;base64,QQ==';this.onload();}};
 b.run('bindSendBox("a",{})');
 const event={type:'paste',clipboardData:{files:[{type:'image/png',name:'x',size:1}],getData:()=>'混合文本'},
   preventDefault(){this.prevented=true;}};
 b.node('msgbox').dispatchEvent(event); await flush();
 assert.equal(event.prevented,undefined);
 assert.equal(b.run('imageDraft("a").items.length'),1);
});


test('发送所有权：旧POST的202/non202/catch都不能替换最新槽或回显', async () => {
 for(const result of ['202','500','catch']){
  let resolve,reject;
  const b=boot((url,opts={})=>url.endsWith('/message')?new Promise((a,z)=>{resolve=a;reject=z;}):frontendFetch(url));
  b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{hosted:true,hosted_id:"h"})'); typeDraft(b,'old');
  const old=b.node('sendbtn').onclick();
  b.run('sendJobs.a={token:999,jobId:"new",status:"queued",text:"new"}; pendingEcho.a={token:999,jobId:"new",text:"new"}');
  if(result==='catch') reject(Error('old offline'));
  else resolve({ok:result==='202',status:Number(result),json:async()=>({job_id:'old',error:result==='500'?'old error':undefined})});
  await old; assert.equal(b.run('sendJobs.a.jobId'),'new'); assert.equal(b.run('pendingEcho.a.jobId'),'new');
 }
});

test('发送所有权：轮询超时仅查询未知不标失败，保留服务端job和回显', async () => {
 let clock=1000000; let finish;
 const b=boot(async url=>{
   if(url.endsWith('/message')) return {ok:true,status:202,json:async()=>({job_id:'j'})};
   if(url==='/jobs/j') return new Promise(r=>finish=r);
   return frontendFetch(url);
 });
 b.context.Date=class extends Date { static now(){return clock;} };
 b.context.setTimeout=fn=>{fn();return 1;};
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{hosted:true,hosted_id:"h"})'); typeDraft(b,'long task'); const send=b.node('sendbtn').onclick(); await flush();
 clock+=31*60*1000; finish(response({status:'running'})); await send;
 assert.equal(b.run('sendJobs.a.status'),'unknown'); assert.equal(b.run('sendJobs.a.jobId'),'j'); assert.equal(b.run('pendingEcho.a.failed'),undefined);
 assert.match(b.node('sendst').textContent,/状态查询未知，任务可能仍在执行/);
});


test('发送所有权：旧分页响应切页后不得平移新会话echo窗口', async () => {
 let finish;
 const b=boot(async url=>url.includes('?before=')?new Promise(r=>finish=r):frontendFetch(url));
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],hasMore:true,start:1,cursor:2,total:2}');
 const page=b.run('loadEarlier()');
 b.run('view={project:"/q",session:"b"}; curPanel={type:"conv",key:"b"}; convState={id:"b",msgs:[],hasMore:true,start:1,cursor:2,total:2}; pendingEcho.b={text:"new",token:2,after:2}');
 finish(response({messages:[{role:'user',parts:[]}],start:0,total:4,size:4,shift:2})); await page;
 assert.equal(b.run('pendingEcho.b.after'),2); assert.equal(b.run('convState.msgs.length'),0);
});


test('发送所有权：后台回显收尾不重绘其他会话，当前终态立即移除回显DOM', () => {
 const b=boot();
 b.run('view={project:"/q",session:"b"}; curPanel={type:"conv",key:"b"}; convState={id:"b",msgs:[],total:0}; pendingEcho.a={text:"A",token:1}');
 const writes=b.node('conv').htmlWrites;
 b.run('markEchoFailed("a",1)'); assert.equal(b.node('conv').htmlWrites,writes);
 b.run('view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],total:0}; pendingEcho.a={text:"A",token:2}; renderConvList(); settleEcho("a",2)');
 assert.doesNotMatch(b.node('conv').innerHTML,/用户 · 发送中/);
});


test('终态收敛：实际failed轮询保留标红气泡，不被普通转录对账删除', async () => {
 const b=boot(async url=>{
  if(url.endsWith('/message')) return {ok:true,status:202,json:async()=>({job_id:'j'})};
  if(url==='/jobs/j') return response({id:'j',status:'failed',error:'execution error'});
  return frontendFetch(url);
 }); b.context.setTimeout=fn=>{fn();return 1;};
 b.run('renderMain=()=>{}; view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],start:0,cursor:0,total:0}; bindSendBox("a",{hosted:true,hosted_id:"h"})');
 typeDraft(b,'failed message'); await b.node('sendbtn').onclick();
 assert.equal(b.run('pendingEcho.a?.failed'),true);
 assert.match(b.node('conv').innerHTML,/pending failed/); assert.match(b.node('conv').innerHTML,/发送失败/);
 assert.match(b.node('conv').innerHTML,/消息未送达/);
 b.run('convState.msgs=[{role:"user",parts:[{type:"text",text:"failed message"}]}]; renderConvList()');
 assert.equal(b.run('pendingEcho.a?.failed'),true); assert.match(b.node('conv').innerHTML,/pending failed/);
});

test('终态收敛：unknown槽由队列事实cancelled/failed/done收尾，非终态恢复', async () => {
 for(const status of ['cancelled','failed','done','running','queued']){
  const job={id:'j',status,text:'same',error:status==='failed'?'execution error':undefined};
  const b=boot(async url=>url.endsWith('/jobs')?response({session:'a',running:status==='running'?[job]:[],queued:status==='queued'?[job]:[],recent:['cancelled','failed','done'].includes(status)?[job]:[]}):frontendFetch(url));
  b.run('renderMain=()=>{}; view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],start:0,total:0,cursor:0}; sendJobs.a={token:1,jobId:"j",text:"same",status:"unknown",error:"query failed"}; pendingEcho.a={token:1,jobId:"j",text:"same",after:0}; renderConvList()');
  await b.run('loadQueue("a")');
  assert.equal(b.run('sendJobs.a.status'),status,status);
  if(status==='failed'){ assert.equal(b.run('pendingEcho.a?.failed'),true); assert.match(b.node('conv').innerHTML,/pending failed/); }
  else if(status==='done'||status==='cancelled'){ assert.equal(b.run('pendingEcho.a'),undefined); assert.doesNotMatch(b.node('conv').innerHTML,/same/); }
  else assert.equal(b.run('pendingEcho.a?.text'),'same');
 }
});

test('终态收敛：外部取消或整体中断快照使旧poll失效，旧job不得污染最新同文', async () => {
 for(const terminal of ['cancelled','failed','done']){
  let finish, polls=0;
  const b=boot(async url=>{
   if(url.endsWith('/message')) return {ok:true,status:202,json:async()=>({job_id:'j'})};
   if(url==='/jobs/j') return ++polls===1 ? new Promise(r=>finish=r) : response({status:'failed',error:'late fallback'});
   if(url==='/sessions/a/jobs') return response({session:'a',running:[],queued:[],recent:[{id:'j',status:terminal,text:'same',error:terminal==='failed'?'exit error':undefined}]});
   return frontendFetch(url);
  }); b.context.setTimeout=fn=>{fn();return 1;};
  b.run('renderMain=()=>{}; view={project:"/p",session:"a"}; curPanel={type:"conv",key:"a"}; convState={id:"a",msgs:[],total:0,cursor:0,start:0}; bindSendBox("a",{hosted:true,hosted_id:"h"})');
  typeDraft(b,'same'); const send=b.node('sendbtn').onclick(); await flush();
  await b.run('loadQueue("a")');
  finish(response({status:'running'})); await send;
  assert.equal(b.run('sendJobs.a.status'),terminal);
  b.run('sendJobs.a={token:999,jobId:"new",status:"queued",text:"same"}; pendingEcho.a={token:999,jobId:"new",text:"same",after:0}');
  await b.run('loadQueue("a")');
  assert.equal(b.run('sendJobs.a.jobId'),'new'); assert.equal(b.run('sendJobs.a.status'),'queued'); assert.equal(b.run('pendingEcho.a.jobId'),'new'); assert.equal(b.run('pendingEcho.a.failed'),undefined);
 }
});

test('effort 下拉即切并软同步服务端值', async () => {
  const requests=[];
  const b=boot(async(url, opts={})=>{
    requests.push([url, opts.body]);
    if(url==='/sessions/sid/effort') return response({effort:'high'});
    return response({effort:'high', approval:'auto', commands:[]});
  });
  b.context.setTimeout=()=>0; b.context.clearTimeout=()=>{};   // 瞬时提示的回落定时器不真的排
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; bindSendBox("sid", {})');
  const sel=b.node('effortsel');
  sel.value='high';
  sel.dispatchEvent({type:'change'});
  await new Promise(r=>setImmediate(r));
  const effortCall = requests.find(r=>r[0]==='/sessions/sid/effort');
  assert.ok(effortCall, '应发出 effort POST');
  assert.equal(effortCall[0], '/sessions/sid/effort');
  assert.equal(effortCall[1], JSON.stringify({effort:'high'}));
  // 软同步：detail 带 effort 时回填下拉，commands 进全局目录
  b.run('updateHostedControls({effort:"low", approval:"auto", commands:["model"]})');
  assert.equal(sel.value, 'low');
  assert.equal(b.run('sessionCommands[0]'), 'model');
});

test('fast 开关：会话页渲染、新建页不渲染、未托管禁用', () => {
  const b=boot();
  const conv=b.run('composerHtml("conv", {hosted:false})');
  assert.match(conv, /id="fastcb"/);
  assert.match(conv, /id="fastcb"[^>]*disabled/, '未托管应禁用');
  const hosted=b.run('composerHtml("conv", {hosted:true})');
  assert.doesNotMatch(hosted, /id="fastcb"[^>]*disabled/);
  const fresh=b.run('composerHtml("new", {})');
  assert.doesNotMatch(fresh, /id="fastcb"/);
});

test('fast 开关 POST /fast，失败回滚勾选；detail 软同步', async () => {
  const requests=[];
  const b=boot(async(url, opts={})=>{
    requests.push([url, opts.body && JSON.parse(opts.body)]);
    if(url==='/sessions/sid/fast') return response({job_id:'j1'});
    return response({});
  });
  b.context.setTimeout=()=>0; b.context.clearTimeout=()=>{};   // 瞬时提示的回落定时器不真的排
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; bindSendBox("sid", {hosted:true})');
  const cb=b.node('fastcb');
  assert.ok(cb, '会话页应有 fast 开关');
  assert.equal(cb.disabled, false);
  cb.checked=true;
  cb.dispatchEvent({type:'change'});
  await new Promise(r=>setImmediate(r));
  const fastCall = requests.find(r=>r[0]==='/sessions/sid/fast');
  assert.ok(fastCall, '应发出 fast POST');
  assert.deepEqual(fastCall[1], {fast:true});
  // 失败路径：非 2xx 回滚勾选
  const b2=boot(async(url)=>{
    if(url==='/sessions/sid/fast') return {ok:false,status:409,json:async()=>({error:'fast 仅托管会话支持'})};
    return response({});
  });
  b2.context.setTimeout=()=>0; b2.context.clearTimeout=()=>{};
  b2.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; bindSendBox("sid", {hosted:true})');
  const cb2=b2.node('fastcb');
  cb2.checked=true;
  cb2.dispatchEvent({type:'change'});
  await new Promise(r=>setImmediate(r));
  assert.equal(cb2.checked, false, '切换失败应回滚');
  // 软同步：detail 的 fast/托管状态回填开关
  b.run('updateHostedControls({hosted:true, fast:true})');
  assert.equal(cb.checked, true);
  b.run('updateHostedControls({hosted:false})');
  assert.equal(cb.checked, false);
  assert.equal(cb.disabled, true);
});

test('composer 结构：队列 chip 在模型行内、次要控件包进 extra、概览含计数', () => {
  const b=boot();
  const conv=b.run('composerHtml("conv",{hosted:false})');
  assert.match(conv,/queue-chip" id="queue"/);
  assert.doesNotMatch(conv,/queue-wrap/);
  assert.match(conv,/composer-extra/);
  assert.match(conv,/id="cogbtn"/);
  const fresh=b.run('composerHtml("new",{})');
  assert.match(fresh,/queue-chip" id="queue"/);
  assert.match(fresh,/composer-extra/);
  assert.match(b.run('overviewHtml({id:"a"})'),/id="convcount"/);
});

test('指令 token 提取与前缀过滤', () => {
  const b=boot();
  assert.equal(b.run('commandToken("/mod")'), '/mod');
  assert.equal(b.run('commandToken("/model sonnet")'), null);
  assert.equal(b.run('commandToken("hi /model")'), null);
  assert.equal(b.run('commandToken("")'), null);
  assert.equal(b.run('JSON.stringify(filterCommands(["model","compact","review"], "/m"))'), '["model"]');
  assert.equal(b.run('JSON.stringify(filterCommands(["model"], "/M"))'), '[]');
  assert.equal(b.run('JSON.stringify(filterCommands(["model"], null))'), '[]');
});

test('指令提示按使用频率排序，次数相同保持原顺序', () => {
  const b = boot();
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  b.run('recordCommandUse("/review")');
  b.run('recordCommandUse("/review with args")');
  b.run('recordCommandUse("/model sonnet")');
  b.run('recordCommandUse("not a command")');
  assert.equal(b.run('loadCommandFreq().review'), 2);
  assert.equal(b.run('JSON.stringify(filterCommands(["model","compact","review"], "/"))'),
               '["review","model","compact"]');
  b.context.localStorage = {getItem(){ throw Error("blocked"); }, setItem(){ throw Error("blocked"); }};
  assert.equal(b.run('JSON.stringify(filterCommands(["model","compact"], "/m"))'), '["model"]');
});

test('指令频率表只接受正整数并免疫原型键冲突', () => {
  const b = boot();
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  store.slash_cmd_freq = JSON.stringify({model: 2, bad: 0.5, zero: 0, neg: -1, text: "3", arr: []});
  assert.equal(b.run('JSON.stringify(loadCommandFreq())'), '{"model":2}');
  store.slash_cmd_freq = '{bad';
  assert.equal(b.run('JSON.stringify(loadCommandFreq())'), '{}');
  b.run('recordCommandUse("/constructor")');
  b.run('recordCommandUse("/toString")');
  b.run('recordCommandUse("/constructor")');
  assert.deepEqual(JSON.parse(store.slash_cmd_freq), {constructor: 2, toString: 1});
  assert.equal(b.run('JSON.stringify(filterCommands(["toString","constructor"], "/"))'),
               '["constructor","toString"]');
  b.context.localStorage = {getItem(){ return null; }, setItem(){ throw Error("quota"); }};
  assert.doesNotThrow(() => b.run('recordCommandUse("/model")'));
  assert.equal(b.run('JSON.stringify(filterCommands(["model"], "/m"))'), '["model"]');
});

test('发送成功后才记录斜杠指令使用次数', async () => {
  let accept = true;
  const b = boot(async url => {
    if(url === '/sessions/sid/message')
      return accept ? {ok:true, status:202, json:async()=>({job_id:'j-1'})}
                    : {ok:false, status:409, json:async()=>({error:'busy'})};
    if(url === '/jobs/j-1') return response({status:'done'});
    if(url === '/sessions') return response([]);
    throw Error('unexpected fetch ' + url);
  });
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  b.context.setTimeout = fn => { fn(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); bindSendBox("sid", {})');
  b.node('msgbox').value = '/compact';
  await b.node('sendbtn').onclick();
  assert.equal(b.run('loadCommandFreq().compact'), 1);
  accept = false;
  b.node('msgbox').value = '/compact again';
  await b.node('sendbtn').onclick();
  assert.equal(b.run('loadCommandFreq().compact'), 1, '失败请求不计数');
});

test('新建会话发送成功也记录斜杠指令使用次数', async () => {
  const b = boot(async url => {
    if(url === '/new') return {ok:true, status:202, json:async()=>({job_id:'j-1'})};
    if(url === '/jobs/j-1') return response({status:'done'});
    throw Error('unexpected fetch ' + url);
  });
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  b.context.setTimeout = fn => { fn(); return 1; };
  b.run('view={project:"/p",session:null,new:true}; renderMain=()=>{}; curPanel={type:"new",key:"/p"}; bindNewBox({cwd:"/p"})');
  b.node('msgbox').value = '/init';
  await b.node('sendbtn').onclick();
  assert.equal(b.run('loadCommandFreq().init'), 1);
});

test('指令提示面板键盘补全，目录为空不弹', () => {
  const b=boot();
  b.run('wireCommandHints(document.getElementById("msgbox"), () => ["model","mcp"])');
  const box=b.node('msgbox'), panel=b.node('cmdhints');
  box.value='/m';
  box.dispatchEvent({type:'input'});
  assert.equal(panel.hidden, false);
  box.dispatchEvent({type:'keydown', key:'ArrowDown', preventDefault(){}});
  box.dispatchEvent({type:'keydown', key:'Tab', preventDefault(){}});
  assert.equal(box.value, '/mcp ');
  assert.equal(panel.hidden, true);
  b.run('wireCommandHints(document.getElementById("msgbox"), () => [])');
  box.value='/x';
  box.dispatchEvent({type:'input'});
  assert.equal(panel.hidden, true);
});

test('斜杠提示展开时 Enter 只补全不发送，收起后 Enter 才发送', () => {
  const b=boot();
  b.run('bindComposerKeys(); wireCommandHints(document.getElementById("msgbox"), () => ["model","mcp"])');
  const box=b.node('msgbox'), panel=b.node('cmdhints');
  box.value='/mo'; box.dispatchEvent({type:'input'});
  assert.equal(panel.hidden,false);
  const enter=()=>({type:'keydown', key:'Enter', shiftKey:false, isComposing:false, keyCode:13,
    preventDefault(){this.defaultPrevented=true;}});
  box.dispatchEvent(enter());
  assert.equal(box.value,'/model ','Enter 把选中项补全进输入框');
  assert.equal(panel.hidden,true,'补全后收起面板');
  assert.equal(b.node('sendbtn').clickCount || 0,0,'提示展开时 Enter 不触发发送');
  box.dispatchEvent(enter());
  assert.equal(b.node('sendbtn').clickCount,1,'面板收起后 Enter 恢复发送');
});

test('新建会话：slash 提示来自服务端扫描的项目命令目录', async () => {
  const b=boot(async url=>{
    if(url.startsWith('/commands?')) return response({commands:['deploy','init']});
    return frontendFetch(url);
  });
  b.run('bindNewBox({cwd:"/p"})'); await flush();
  const box=b.node('msgbox');
  box.value='/de'; box.dispatchEvent({type:'input'});
  assert.equal(b.node('cmdhints').hidden,false,'命中项目命令时展开提示');
  box.dispatchEvent({type:'keydown', key:'Enter', shiftKey:false, isComposing:false, keyCode:13,
    preventDefault(){}});
  assert.equal(box.value,'/deploy ');
  assert.equal(b.node('sendbtn').clickCount || 0,0);
});

test('发送框自动隐藏的样式与事件逻辑已移除', () => {
  assert.doesNotMatch(html, /conv-hide|wireConvAutoHide|convHideTimer|convIsIOS/);
  assert.match(html, /main\.convview \.composer\{flex:none;margin:10px 18px 12px\}/);
});

test('沉浸模式：会话头按钮切换、仅会话视图生效、偏好跨视图保留', async () => {
  const b=boot(async url => {
    if(url === '/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',
      tokens:{},tool_uses:{},subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
    return response({});
  });
  await b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  const zenBtn=b.node('zenbtn');
  assert.ok(zenBtn, '会话头渲染沉浸按钮');
  assert.match(b.node('main').innerHTML, /id="zenbtn"[^>]*aria-pressed="false"/);
  // 会话视图（main 带 convview）里开启：body 进入沉浸态并标记会话视图
  b.node('main').classList.add('convview');
  zenBtn.click();
  assert.equal(zenBtn.dataset.attr_aria_pressed, 'true');
  assert.ok(zenBtn.classList.contains('on'));
  assert.ok(b.context.document.body.classList.contains('zen'), '会话视图开启沉浸');
  assert.ok(b.context.document.body.classList.contains('insession'));
  // 离开会话视图（renderMain 摘掉 convview 后 applyZen）：沉浸态解除、偏好保留
  b.node('main').classList.remove('convview');
  b.run('applyZen()');
  assert.equal(b.context.document.body.classList.contains('zen'), false);
  assert.equal(b.context.document.body.classList.contains('insession'), false);
  assert.equal(b.run('zenPref'), true, '偏好不随离开会话重置');
  // 再次经 renderMain 进入会话视图：沉浸按偏好自动恢复
  b.run('view={project:null,session:"sid",pending:false,hosted:false}; renderMain()');
  assert.ok(b.node('main').classList.contains('convview'));
  assert.ok(b.context.document.body.classList.contains('zen'), '重回会话视图恢复沉浸');
});

test('token 概览临时退出沉浸：偏好保留、刷新不强回、重进恢复', async () => {
  const b=boot(async url => {
    if(url === '/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',
      tokens:{},tool_uses:{},subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
    return response({});
  });
  await b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  b.node('main').classList.add('convview');
  b.run('setZen(true)');
  assert.ok(b.context.document.body.classList.contains('zen'));
  // 点击 token chip 看概览：临时退出沉浸，偏好不动、按钮随视觉态熄灭
  b.node('tokchip').click();
  assert.equal(b.context.document.body.classList.contains('zen'), false, '临时退出沉浸');
  assert.equal(b.run('zenPref'), true, '点击概览不清除偏好');
  assert.equal(b.node('zenbtn').dataset.attr_aria_pressed, 'false');
  // 轮询刷新（renderMain→applyZen）不得把临时退出翻回沉浸
  b.run('applyZen()');
  assert.equal(b.context.document.body.classList.contains('zen'), false, '刷新不强制恢复沉浸');
  // 离开会话视图再回来：临时退出失效，按偏好恢复沉浸
  b.node('main').classList.remove('convview');
  b.run('applyZen()');
  b.node('main').classList.add('convview');
  b.run('applyZen()');
  assert.ok(b.context.document.body.classList.contains('zen'), '重进会话视图按偏好恢复沉浸');
  // 沉浸中手动点 ⛶ 关闭：落盘偏好
  b.node('zenbtn').click();
  assert.equal(b.context.document.body.classList.contains('zen'), false);
  assert.equal(b.run('zenPref'), false, '手动关闭落盘');
});

test('输入框自动增高上限：窄屏 25% 视口、桌面 40%', () => {
  for(const [narrow, expected] of [[true, 200], [false, 320]]){
    const b=boot(async () => response({}), {matchMedia:() => ({matches:narrow})});
    b.context.window.innerHeight = 800;
    const box=b.node('msgbox');
    box.scrollHeight = 99999;
    b.run('autosizeComposer(document.getElementById("msgbox"))');
    assert.equal(box.style.height, expected + 'px', (narrow ? '窄屏' : '桌面') + '上限');
  }
});

test('会话页返回按钮回到进入来源（托管/待处理列表），会话间切换不覆盖来源', async () => {
  const detail = id => response({id, cwd:'/project', state:'idle',
    tokens:{}, tool_uses:{}, subagents:[], tasks:[]});
  const b=boot(async url => {
    if(url === '/sessions/sid' || url === '/sessions/sid2') return detail(url.slice('/sessions/'.length));
    if(url.startsWith('/sessions/') && url.includes('/messages')) return response({messages:[],total:0,end:0,size:0});
    return response({});
  });
  // 从托管列表进入会话：返回标签与目标都是托管列表
  await b.run('view={hosted:true,project:null,session:null,new:false}; navigate({project:"/project",session:"sid",new:false})');
  await new Promise(r=>setTimeout(r,0));
  assert.equal(b.node('back').dataset.attr_aria_label, '返回托管列表');
  // 会话间切换（/clear 换新 sid 场景）不覆盖来源
  await b.run('navigate({project:"/project",session:"sid2",new:false})');
  await new Promise(r=>setTimeout(r,0));
  b.node('back').click();
  assert.equal(b.run('view.hosted'), true, '切换会话后返回仍是托管列表');
  // 从待处理列表进入：返回待处理列表
  await b.run('view={pending:true,project:null,session:null,new:false}; navigate({project:"/project",session:"sid",new:false})');
  await new Promise(r=>setTimeout(r,0));
  assert.equal(b.node('back').dataset.attr_aria_label, '返回待处理列表');
  b.node('back').click();
  assert.equal(b.run('view.pending'), true, '返回待处理列表');
  // 直链/刷新进入（无来源，不走 navigate 直接渲染会话视图）：回退默认项目列表
  await b.run('sessionReturn=null; view={project:"/project",session:"sid",new:false}; renderMain()');
  await new Promise(r=>setTimeout(r,0));
  assert.equal(b.node('back').dataset.attr_aria_label, '返回项目列表');
  b.node('back').click();
  assert.equal(b.run('view.session'), null, '返回离开会话视图');
});

for(const [device, narrow, navigator] of [
  ['移动端', true, {userAgent:'Android'}],
  ['iPhone', true, {userAgent:'iPhone'}],
  ['iPad', true, {platform:'MacIntel',maxTouchPoints:5}],
  ['桌面端', false, {}],
]){
  test(`${device}会话页滚动时发送框常驻，不安排回弹或改变阅读位置`, async () => {
    const b = boot(async url => {
      if(url === '/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',
        tokens:{},tool_uses:{},subagents:[],tasks:[]});
      if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
      return response({});
    }, {matchMedia:() => ({matches:narrow,addEventListener(){}}), navigator});
    await b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
    assert.match(b.node('main').innerHTML, /conv-top/);
    const timers = [];
    b.context.setTimeout = (fn, ms) => { timers.push(fn); return timers.length; };
    const conv = b.node('conv'), comp = b.node('convcomposer');
    for(const scrollTop of [0, 150]){
      Object.assign(conv, {scrollHeight:1000,scrollTop,clientHeight:800});
      conv.dispatchEvent({type:'scroll'});
      assert.equal(comp.classList.contains('conv-hide'), false, '滚动时不隐藏发送框');
      conv.dispatchEvent({type:'scrollend'});
      assert.equal(conv.scrollTop, scrollTop, '滚动停止不强制顶底');
    }
    assert.equal(timers.length, 0, '滚动不安排回弹定时器');
  });
}

test('工具卡按类型显示摘要、状态与 diff 统计', () => {
  const b = boot();
  b.run('convState.detail={state:"working",subagents:[]}');
  const edit = b.run(`toolPartHtml({type:"tool",tool_use_id:"t1",name:"Edit",
    input_data:{file_path:"src/a.py"},
    result:{kind:"diff",text:"+a",stats:{added:1,removed:1}}})`);
  assert.match(edit, /src\/a\.py/);
  assert.match(edit, /\+1/);
  assert.match(edit, /-1/);
  assert.match(edit, /完成/);
  assert.match(edit, /data-dkey="tool:t1"/);

  const read = b.run(`toolPartHtml({type:"tool",tool_use_id:"t2",name:"Read",
    input_data:{file_path:"a.py"},result:{kind:"text",text:"secret"}})`);
  assert.match(read, /a\.py/);
  assert.match(read, /tool-result-fold/);
  assert.doesNotMatch(read, /tool-result-fold[^>]* open/, '成功的 Read 结果默认不展开');
  assert.match(read, /secret/);

  const running = b.run(`toolPartHtml({type:"tool",tool_use_id:"t3",name:"Bash",
    input_data:{command:"sleep 1"}})`);
  assert.match(running, /运行中/);
  assert.match(running, /sleep 1/);
});

test('连续同名工具折叠成一组，并汇总增删行数', () => {
  const b = boot();
  const html = b.run(`convGroupHtml({role:"assistant",ts:0,parts:[
    {type:"tool",tool_use_id:"a",name:"Read",input_data:{file_path:"a.py"}},
    {type:"tool",tool_use_id:"b",name:"Read",input_data:{file_path:"b.py"}},
    {type:"tool",tool_use_id:"c",name:"Edit",input_data:{file_path:"c.py"},
     result:{kind:"diff",text:"+x",stats:{added:1,removed:0}}}
  ]})`);
  assert.match(html, /tool-group/);
  assert.match(html, /×2/);
  assert.match(html, /a\.py, b\.py/);
  assert.match(html, /c\.py/);
});

test('长工具结果按需打开纯文本，合并、独立和子代理卡都保留全文入口', () => {
  const b = boot();
  b.run(`convState.id = 'parent::agent-abc';
    const longResult = {type:'tool_result', kind:'text', text:'字'.repeat(8000)+'…', full_ref:'42-1-abc'};`);
  for(const expr of ['longResult', '{type:"tool", name:"Read", result:longResult}',
                     '{type:"tool", name:"Agent", result:longResult}',
                     '{...longResult,kind:"diff"}', '{...longResult,kind:"error"}']){
    const markup = b.run(`toolPartHtml(${expr})`);
    assert.match(markup, /查看全文/);
    assert.match(markup, /href="\/sessions\/parent%3A%3Aagent-abc\/tool-result\?ref=42-1-abc"/);
    assert.match(markup, /target="_blank" rel="noopener"/);
    assert.ok(markup.includes('字'.repeat(8000)));
  }
  assert.doesNotMatch(b.run('toolResultHtml({type:"tool_result",text:"本来就有省略号…"})'), /查看全文/);
  const link = {getAttribute:()=>'/sessions/sid/tool-result?ref=42-1-abc',
    classList:makeClassList(), setAttribute(){assert.fail('全文链接不应被改成文件预览');}};
  link.classList.add('tool-full');
  b.context.group = {querySelectorAll:sel => sel==='a[href]' ? [link] : []};
  b.run('rewriteConvLinks(group, "/work")');
});

test('压缩边界、压缩摘要与思考过程折叠渲染', () => {
  const b = boot();
  const compact = b.run(`convGroupHtml({role:"system",ts:0,parts:[
    {type:"compact",trigger:"manual",pre_tokens:1000,duration_ms:2000,text:"Conversation compacted"},
    {type:"compact_summary",text:"压缩后的摘要"}
  ]})`);
  assert.match(compact, /上下文已压缩/);
  assert.match(compact, /压缩前 1\.0k tok/);
  assert.match(compact, /压缩摘要/);

  const thinking = b.run(`convGroupHtml({role:"assistant",ts:0,parts:[
    {type:"thinking",text:"先看目录"}, {type:"text",text:"开始处理"}
  ]})`);
  assert.match(thinking, /思考过程/);
  assert.match(thinking, /先看目录/);
  assert.match(thinking, /开始处理/);
});

test('子代理卡片与后台任务条使用 detail 中已有的运行状态', () => {
  const b = boot();
  b.run('convState.id="parent"; convState.detail={state:"working",subagents:[' +
    '{tid:"t1",type:"Explore",description:"scan",state:"running",async:true,agent_id:"abc"}]}');
  const card = b.run(`convGroupHtml({role:"assistant",ts:0,parts:[
    {type:"tool",tool_use_id:"t1",name:"Agent",input_data:{description:"scan"}}]})`);
  assert.match(card, /Explore/);
  assert.match(card, /运行中/);
  assert.match(card, /后台/);
  assert.match(card, /data-open-subagent="parent::agent-abc"/);

  b.run('renderBgStrip()');
  assert.equal(b.node('bgstrip').hidden, false);
  assert.match(b.node('bgstrip').innerHTML, /后台任务/);
  assert.match(b.node('bgstrip').innerHTML, /Explore/);
  b.run('convState.detail={state:"idle",subagents:[{tid:"t1",state:"done"}]}; renderBgStrip()');
  assert.equal(b.node('bgstrip').hidden, true);
});

test('上下文 token chip 随详情更新，消息区有复制按钮', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  b.run('applySessionDetail({id:"sid",state:"idle",context_tokens:12000,' +
    'tokens:{input:100,output:200,cache_read:50},subagents:[],tasks:[]})');
  assert.equal(b.node('tokchip').hidden, false);
  assert.match(b.node('tokchip').textContent, /12\.0k/);
  const group = b.run('convGroupHtml({role:"assistant",ts:0,parts:[{type:"text",text:"hi"}]})');
  assert.match(group, /data-copy/);
});

test('连接中断时显示连接徽章', () => {
  const b = boot();
  b.run('view={project:"/p",session:"sid",new:false}; sseDown={global:false,session:true}; updateConnBadge()');
  assert.equal(b.node('connbadge').hidden, false);
  b.run('sseDown.session=false; updateConnBadge()');
  assert.equal(b.node('connbadge').hidden, true);
});

test('工具/子代理状态变化会进入分组签名，缓存节点不会停在运行中', () => {
  const b = boot();
  const group = '{role:"assistant",ts:0,parts:[{type:"tool",tool_use_id:"t1",name:"Agent"}]}';
  b.run('convState.detail={state:"working",subagents:[{tid:"t1",state:"running"}]}');
  const running = b.run('convGroupSig(' + group + ')');
  b.run('convState.detail={state:"idle",subagents:[{tid:"t1",state:"done"}]}');
  const done = b.run('convGroupSig(' + group + ')');
  assert.notEqual(running, done);

  const textGroup = '{role:"assistant",ts:0,parts:[{type:"text",text:"hi"}]}';
  const before = b.run('convGroupSig(' + textGroup + ')');
  b.run('convState.detail={state:"idle",subagents:[{tid:"t2",state:"done"}]}');
  assert.equal(b.run('convGroupSig(' + textGroup + ')'), before, '无状态依赖的文本组不因详情变化重绘');
});

test('visualViewport 只在未缩放且差值足够大时才缩短 body', () => {
  const b = boot();
  const writes = [];
  b.context.document.documentElement = {
    style: {setProperty(name, value){ writes.push([name, value]); }},
  };
  b.context.window.innerHeight = 800;
  b.context.window.visualViewport = {scale:1, height:500, addEventListener(){}};
  b.run('trackVisualViewport()');
  assert.deepEqual(writes[writes.length - 1], ['--keyboard-height', '300px']);

  b.context.window.visualViewport.scale = 2;
  b.run('trackVisualViewport()');
  assert.deepEqual(writes[writes.length - 1], ['--keyboard-height', '0px'], '缩放不算键盘');

  b.context.window.visualViewport.scale = 1;
  b.context.window.visualViewport.height = 760;
  b.run('trackVisualViewport()');
  assert.deepEqual(writes[writes.length - 1], ['--keyboard-height', '0px'], '地址栏小差值不缩短');

  b.context.window.visualViewport.height = 0;
  b.run('trackVisualViewport()');
  assert.deepEqual(writes[writes.length - 1], ['--keyboard-height', '0px'], '瞬时 0 高度不缩短');
});

test('图片灯箱与消息复制基础数据齐全', () => {
  const b = boot();
  const image = b.run('imageHtml({media_type:"image/png",data:"aW1hZ2U="})');
  assert.match(image, /data-lightbox="1"/);
  const group = b.run('convGroupHtml({role:"assistant",ts:0,parts:[{type:"text",text:"hi"}]})');
  assert.match(group, /data-copy/);
  assert.equal(b.run('groupCopyText({parts:[{type:"text",text:"a"},{type:"tool"},{type:"text",text:"b"}]})'), 'a\n\nb');

  const box = b.node('lightbox'), img = b.node('lightboximg');
  box.querySelector = () => img;
  b.run('openLightbox("data:image/png;base64,abc", "alt")');
  assert.equal(box.hidden, false);
  assert.equal(img.src, 'data:image/png;base64,abc');
  b.run('closeLightbox()');
  assert.equal(box.hidden, true);
});

test('detail 状态未变化时不重绘消息，变化时才触发', () => {
  const b = boot();
  b.run('view={project:"/p",session:"sid",new:false}; curPanel={type:"conv",key:"sid"}');
  const first = b.run('applySessionDetail({id:"sid",state:"working",subagents:[{tid:"t",state:"running"}],tokens:{},tool_uses:{},tasks:[]})');
  const same = b.run('applySessionDetail({id:"sid",state:"working",subagents:[{tid:"t",state:"running"}],tokens:{},tool_uses:{},tasks:[]})');
  const changed = b.run('applySessionDetail({id:"sid",state:"idle",subagents:[{tid:"t",state:"done"}],tokens:{},tool_uses:{},tasks:[]})');
  assert.equal(first, true);
  assert.equal(same, false);
  assert.equal(changed, true);
});

test('异步 Agent 启动回执无论 async 标记如何都不展示', () => {
  const b = boot();
  const html = b.run(`convGroupHtml({role:"assistant",ts:0,parts:[
    {type:"tool",tool_use_id:"t1",name:"Agent",input_data:{description:"scan"},
     result:{kind:"text",text:"Async agent launched successfully. (This tool result is internal metadata)"}}
  ]})`);
  assert.match(html, /Agent/);
  assert.doesNotMatch(html, /Async agent launched/);
  assert.doesNotMatch(html, /internal metadata/);
});

test('snapshot 中的 detail 变化会立即重绘消息状态', () => {
  const b = boot();
  b.run('view={project:"/p",session:"sid",new:false}; curPanel={type:"conv",key:"sid"}');
  b.run('convState={id:"sid",msgs:[{role:"assistant",ts:0,parts:[{type:"text",text:"hi"}]}],total:1,cursor:1,start:0,size:1,hasMore:false,loadingEarlier:false,detail:null,detailKey:null}');
  b.run('let renderCalls=0; renderConvList=()=>{renderCalls++;}');
  b.run('handleSseMessage({type:"snapshot",session:"sid",data:{session:{id:"sid",state:"idle",subagents:[{tid:"t",state:"done"}],tokens:{},tool_uses:{},tasks:[]}}})');
  assert.equal(b.run('renderCalls'), 1);
});

test('限流 chip 只显示警告/拒绝且过期隐藏', () => {
  const b = boot();
  assert.match(b.run('rateLimitChip({hosted_rate_limit:{status:"rejected",resets_at:4102444800}})'), /已限流/);
  assert.match(b.run('rateLimitChip({hosted_rate_limit:{status:"allowed_warning"}})'), /接近限流/);
  assert.equal(b.run('rateLimitChip({hosted_rate_limit:{status:"allowed"}})'), "");
  assert.equal(b.run('rateLimitChip({hosted_rate_limit:{status:"rejected",resets_at:1}})'), "");
  assert.equal(b.run('rateLimitChip({})'), "");
});

test("文件预览链接解析纯函数", () => {
  const b = boot();
  assert.equal(b.run('normLocalPath("F:\\\\a\\\\./b/../c//d/")'), "F:/a/c/d");
  assert.equal(b.run('normLocalPath("//srv/share/x/")'), "//srv/share/x");
  const cwd = "F:/code/proj";
  assert.equal(b.run(`localPathFromHref("docs/s/x.md", "${cwd}")`), "F:/code/proj/docs/s/x.md");
  assert.equal(b.run(`localPathFromHref("../x.md", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`localPathFromHref("F:\\\\code\\\\x.md", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`localPathFromHref("file:///F:/code/x.md", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`localPathFromHref("file://server/share/x.md", "${cwd}")`), "//server/share/x.md");
  assert.equal(b.run(`localPathFromHref("file:///home/u/x.md", "${cwd}")`), "/home/u/x.md");
  assert.equal(b.run(`localPathFromHref("https://a.b/c", "${cwd}")`), null);
  assert.equal(b.run(`localPathFromHref("#anchor", "${cwd}")`), null);
  assert.equal(b.run(`localPathFromHref("//cdn.example/x", "${cwd}")`), null);
  assert.equal(b.run(`localPathFromHref("中文 文档.md", "${cwd}")`), "F:/code/proj/中文 文档.md");
  assert.equal(b.run(`localPathFromHref("a%20b.md", "${cwd}")`), "F:/code/proj/a b.md");
  // 行锚点不参与路径；真含 # 的文件名写成 %23 仍能还原
  assert.equal(b.run(`localPathFromHref("docs/map.json#L892", "${cwd}")`), "F:/code/proj/docs/map.json");
  assert.equal(b.run(`localPathFromHref("F:\\\\code\\\\x.md#L1", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`localPathFromHref("file:///F:/code/x.md#L7", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`localPathFromHref("a%23b.md", "${cwd}")`), "F:/code/proj/a#b.md");
  const enc = encodeURIComponent("F:/code/proj/docs/a/b.md");
  assert.equal(b.run('routeFileUrl([{cwd:"F:/code/proj"}], "F:/code/proj/s/docs/a/b.md")'),
    "/view?path=" + enc);
  assert.equal(b.run('routeFileUrl([{cwd:"F:/code/proj"}], "F:/code/proj/docs/a/b.md")'), null);
  assert.equal(b.run('routeFileUrl([{cwd:"F:/code/proj"}], "F:/other/s/x.md")'), null);
  assert.equal(b.run('routeFileUrl([{cwd:"F:/code/proj"}], "F:/code/proj/s/")'), null);
});

test("inline code 中的完整路径解析为预览链接", () => {
  const b = boot();
  const cwd = "F:/code/proj";
  assert.equal(b.run(`codePathFromText("F:\\\\code\\\\LiveGameLauncher-overlay-mockups\\\\sc1-gift-feed-placement.png", "${cwd}")`),
    "F:/code/LiveGameLauncher-overlay-mockups/sc1-gift-feed-placement.png");
  assert.equal(b.run(`codePathFromText("F:\\\\code\\\\a.png#L12-L20", "${cwd}")`), "F:/code/a.png");
  assert.equal(b.run(`codePathFromText("F:\\\\code\\\\a.py:42", "${cwd}")`), "F:/code/a.py");
  assert.equal(b.run(`codePathFromText("file:///F:/code/x.md", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`codePathFromText("file://server/share/x.png", "${cwd}")`), "//server/share/x.png");
  assert.equal(b.run(`codePathFromText("file:///home/u/x.png", "${cwd}")`), "/home/u/x.png");
  assert.equal(b.run(`codePathFromText("\\\\\\\\srv\\\\share\\\\x.png", "${cwd}")`), "//srv/share/x.png");
  assert.equal(b.run(`codePathFromText("/home/u/x.png", "${cwd}")`), "/home/u/x.png");
  assert.equal(b.run(`codePathFromText("./docs/x.md", "${cwd}")`), "F:/code/proj/docs/x.md");
  assert.equal(b.run(`codePathFromText("../x.md", "${cwd}")`), "F:/code/x.md");
  assert.equal(b.run(`codePathFromText("F:\\\\code\\\\my file.png", "${cwd}")`),
    "F:/code/my file.png");
  // 不带 ./ 前缀的多段相对路径同样可点（末尾必须有扩展名）
  assert.equal(b.run(`codePathFromText("videos/brake-squeal/preview/build/brake-squeal.mp4", "${cwd}")`),
    "F:/code/proj/videos/brake-squeal/preview/build/brake-squeal.mp4");
  assert.equal(b.run(`codePathFromText("preview/build/stills/opening-0-5s.png", "${cwd}")`),
    "F:/code/proj/preview/build/stills/opening-0-5s.png");
  assert.equal(b.run(`codePathFromText("preview\\\\build\\\\stills\\\\x.png", "${cwd}")`),
    "F:/code/proj/preview/build/stills/x.png");
  assert.equal(b.run(`codePathFromText("src/../docs/x.md", "${cwd}")`), "F:/code/proj/docs/x.md");
  // ./ 前缀仍允许带空格的真实文件名
  assert.equal(b.run(`codePathFromText("./my docs/x.md", "${cwd}")`), "F:/code/proj/my docs/x.md");
  // 裸相对路径里的空格是真实文件名的一部分，只要不是命令行就链接
  assert.equal(b.run(`codePathFromText("videos/brake squeal/x.mp4", "${cwd}")`),
    "F:/code/proj/videos/brake squeal/x.mp4");
  assert.equal(b.run(`codePathFromText("preview/stills/opening 1.png", "${cwd}")`),
    "F:/code/proj/preview/stills/opening 1.png");
  // 代码片段、mime、单段文件名、命令行、无扩展名、协议 URL 不动
  for(const s of ["text/html", "README.md", "contact-1fps.png", "key-01..08.png", "src",
                  "a/b/", "localhost:3000/api/x.json", "node --test tests/test_frontend_controls.js",
                  "npx jest tests/a.js", "tests/run.sh --watch", "my docs/x.md",
                  "F:\\\\code\\\\x", "https://a.b/c.png",
                  "`F:\\\\code\\\\a.png`", "F:\\\\code\\\\\${name}.png", "file:foo.png", "()"]){
    assert.equal(b.run(`codePathFromText(${JSON.stringify(s)}, "${cwd}")`), null, s);
  }
  assert.equal(b.run('codePathFromText("./x.md", "")'), null);
  assert.equal(b.run('codePathFromText("a/x.md", "")'), null);
});

test("rewriteCodeFileLinks 包裹灰底路径且跳过代码块/已有链接", () => {
  const b = boot();
  const made = [];
  b.context.document.createElement = tag => {
    const a = {tagName: tag.toUpperCase(), attrs: {}, children: [],
      setAttribute(n, v){ this.attrs[n] = String(v); }, appendChild(c){ this.children.push(c); }};
    made.push(a);
    return a;
  };
  const mk = (text, near) => ({tagName: "CODE", textContent: text, children: [],
    closest: sel => (near && near.indexOf(sel) >= 0 ? {} : null)});
  const linkable = mk("F:\\code\\a.png");
  const nearPre = mk("F:\\code\\a.png", ["pre"]);
  const inAnchor = mk("F:\\code\\a.png", ["a"]);
  const plain = mk("text/html");
  b.run('__codes=[]; __parent={inserted:[], insertBefore(a,c){this.inserted.push([a,c]);}}');
  b.context.__codes = [linkable, nearPre, inAnchor, plain];
  for(const c of b.context.__codes) c.parentNode = b.context.__parent;
  b.run('rewriteCodeFileLinks({querySelectorAll:()=>__codes}, "F:/code/proj")');
  assert.equal(made.length, 1);
  assert.equal(made[0].tagName, "A");
  assert.equal(made[0].className, "filelink");
  assert.equal(made[0].attrs.href, "/view?path=" + encodeURIComponent("F:/code/a.png"));
  assert.equal(made[0].attrs.target, "_blank");
  assert.equal(made[0].attrs.rel, "noopener");
  assert.equal(made[0].title, "F:/code/a.png");
  assert.deepEqual(made[0].children, [linkable]);
  assert.equal(b.context.__parent.inserted.length, 1);
  assert.equal(b.context.__parent.inserted[0][1], linkable);
  // 无 cwd 时不动
  made.length = 0;
  b.context.__parent.inserted.length = 0;
  b.run('rewriteCodeFileLinks({querySelectorAll:()=>__codes}, "")');
  assert.equal(made.length, 0);
  assert.equal(b.context.__parent.inserted.length, 0);
});

test("looksLikeFileName 区分文件名与会话 ID", () => {
  const b = boot();
  assert.equal(b.run('looksLikeFileName("README.md")'), true);
  assert.equal(b.run('looksLikeFileName("spec.V2.MD")'), true);
  assert.equal(b.run('looksLikeFileName("a1b2c3d4-5678-90ab-cdef-1234567890ab")'), false);
  assert.equal(b.run('looksLikeFileName("parent::agent-abc123")'), false);
});

test("单段文件判定不劫持已知会话，未知点号段仍跳预览", () => {
  const b = boot();
  const enc = encodeURIComponent("F:/p/notes.md");
  b.run('sessions=[{id:"notes.md"}]; view={project:"F:/p",session:"notes.md",new:false}');
  assert.equal(b.run('sessionFileRedirectUrl("notes.md")'), null);
  b.run('sessions=[]');
  assert.equal(b.run('sessionFileRedirectUrl("notes.md")'), "/view?path=" + enc);
  assert.equal(b.run('sessionFileRedirectUrl("a1b2c3d4-5678-90ab-cdef-1234567890ab")'), null);
});

test("空项目列表不吞掉 URL 里的项目信息（等数据到达再解析）", () => {
  const b = boot();
  b.run('view={project:"F:/a",session:null,new:false,fullProject:"F:/a/s/docs/x.md"}; resolveViewProject([])');
  assert.equal(b.run('view.fullProject'), "F:/a/s/docs/x.md");
  b.run('resolveViewProject([{cwd:"F:/b"}])');
  assert.equal(b.run('view.fullProject'), undefined);
  b.run('resolveViewProject([{cwd:"F:/a"}])');
  assert.equal(b.run('view.project'), "F:/a");
});

test('发送框提供模板入口，页面有顶层模板浮层', () => {
  const b = boot();
  for (const markup of [b.run('composerHtml("conv", {hosted:false})'),
                        b.run('composerHtml("new", {})')]) {
    assert.match(markup, /id="tplbtn"/);
    assert.match(markup, />模板</);
  }
  assert.match(html, /<div id="tplpop" hidden role="dialog"/);
});

test('模板纯函数：标题、插入与过滤', () => {
  const b = boot();
  assert.equal(b.run('templateTitleFromText("  第一行  " + String.fromCharCode(10) + "第二行")'), '第一行');
  assert.equal(b.run('templateTitleFromText("x".repeat(50))').length, 40);
  assert.equal(b.run('templateTitleFromText("   ")'), '');

  const cases = [
    ['insertTemplateText("abc", 1, 1, "XY")', 'aXYbc', 3],
    ['insertTemplateText("abc", 1, 2, "Z")', 'aZc', 2],
    ['insertTemplateText("abc", 99, 99, "!")', 'abc!', 4],
    ['insertTemplateText("abc", 2, 1, "Z")', 'aZc', 2],
    ['insertTemplateText("", 0, 0, "hi")', 'hi', 2],
  ];
  for (const [expression, value, cursor] of cases) {
    const result = b.run(expression);
    assert.equal(result.value, value, expression);
    assert.equal(result.cursor, cursor, expression);
  }

  b.run('var tpls = [{title:"修 bug",text:"按仓库风格修复"},'
    + '{title:"写测试",text:"cover edge cases"}];');
  assert.equal(b.run('templateFilter(tpls, "BUG").length'), 1);
  assert.equal(b.run('templateFilter(tpls, "cover").length'), 1);
  assert.equal(b.run('templateFilter(tpls, "").length'), 2);
  assert.equal(b.run('templateFilter(tpls, "nomatch").length'), 0);
});

test('模板列表与编辑表单转义 HTML', () => {
  const b = boot();
  b.run('tplPop.list = [{id:"x",title:"<img src=x>",text:"<script>alert(1)</script>"}]');
  const list = b.run('tplPopHtml()');
  assert.doesNotMatch(list, /<img src=x>|<script>/);
  assert.match(list, /&lt;img src=x&gt;/);
  assert.match(list, /&lt;script&gt;/);

  b.run('tplPop.editing = {id:null,title:"<b>",text:"<i>"}');
  const form = b.run('tplPopHtml()');
  assert.doesNotMatch(form, /value="<b>"|<i>/);
  assert.match(form, /value="&lt;b&gt;"/);
  assert.match(form, /&lt;i&gt;/);
});

test('模板浮层渲染搜索、空状态与保存当前输入入口', () => {
  const b = boot();
  b.run('tplPop.list = []; tplPop.query = ""; tplPop.editing = null;');
  assert.match(b.run('tplPopHtml()'), /还没有模板/);

  b.run('tplPop.list = [{id:"a",title:"修 bug",text:"修复"}]; tplPop.query = "nomatch";');
  assert.match(b.run('tplPopHtml()'), /没有匹配的模板/);
  assert.match(b.run('tplPopHtml()'), /id="tplsearch"/);

  b.run('tplPop.query = "";');
  b.node('msgbox').value = "当前草稿";
  assert.match(b.run('tplPopHtml()'), /data-tpl-save-current/);
  b.node('msgbox').value = "   ";
  assert.doesNotMatch(b.run('tplPopHtml()'), /data-tpl-save-current/);
});

test('模板编辑状态优先于列表，摘要截断', () => {
  const b = boot();
  b.run('tplPop.editing = {id:"a",title:"t",text:"body"};');
  const form = b.run('tplPopHtml()');
  assert.match(form, /编辑模板/);
  assert.match(form, /id="tpltext"/);
  assert.doesNotMatch(form, /tplsearch/);
  b.run('tplPop.editing = null;');
  assert.match(b.run('tplPopHtml()'), /tplsearch/);
});

test('模板插入使用光标位置并关闭浮层，保存当前输入预填首行标题', () => {
  const b = boot();
  const box = b.node('msgbox');
  box.value = 'abc';
  box.selectionStart = 1;
  box.selectionEnd = 1;
  b.run('tplPop.open = true; tplPop.list = [{id:"a",title:"t",text:"XY"}]; insertTemplateById("a")');
  assert.equal(box.value, 'aXYbc');
  assert.equal(b.node('tplpop').hidden, true);

  b.run('tplPop.open = true');
  box.value = '  第一行  ' + String.fromCharCode(10) + '第二行';
  b.run('openCurrentAsTemplate()');
  assert.equal(b.run('tplPop.editing.title'), '第一行');
  assert.equal(b.run('tplPop.editing.text'), box.value);
});

test('插入模板会触发 input 监听器（命令提示/自动增高）', () => {
  const b = boot();
  b.context.Event = class InputEvent {
    constructor(type, options) { this.type = type; Object.assign(this, options || {}); }
  };
  const box = b.node('msgbox');
  let oninput = 0, listened = 0;
  box.oninput = () => { oninput++; };
  box.addEventListener('input', () => { listened++; });
  box.value = '';
  b.run('tplPop.open = true; tplPop.list = [{id:"a",title:"t",text:"/help"}]; insertTemplateById("a")');
  assert.equal(oninput, 1);
  assert.equal(listened, 1);
});

test('离开会话视图会关闭模板浮层', () => {
  const b = boot();
  b.run('tplPop.open = true; tplPop.editing = {id:null,title:"",text:""};');
  const pop = b.node('tplpop');
  pop.hidden = false;
  pop.innerHTML = 'stale';
  b.run('clearSessionView()');
  assert.equal(pop.hidden, true);
  assert.equal(b.run('tplPop.open'), false);
});

test('模板标题按 Unicode 码点截断，不拆 emoji', () => {
  const b = boot();
  const title = b.run('templateTitleFromText("x".repeat(39) + "😀")');
  assert.equal(title, 'x'.repeat(39) + '😀');
  assert.equal(Array.from(title).length, 40);
});

test('模板列表预览截断长正文，搜索/插入仍用全文', () => {
  const b = boot();
  b.run('tplPop.list = [{id:"long",title:"t",text:"a".repeat(300)}]');
  const out = b.run('tplPopHtml()');
  assert.match(out, /a{240}…/);
  assert.doesNotMatch(out, /a{241}/);
  assert.equal(b.run('templateFilter(tplPop.list, "a".repeat(250)).length'), 1);
});

test('模板保存/删除防重复提交', async () => {
  const calls = [];
  const b = boot(async (url, opts = {}) => {
    calls.push([url, opts.method || 'GET']);
    if (url === '/prompt-templates') {
      return response({template: {id: 'x', title: 't', text: 'body'}});
    }
    return response({ok: true});
  });
  b.run('tplPop.open = true; tplPop.editing = {id:null,title:"t",text:"body"};');
  await Promise.all([b.run('saveTemplateEditor()'), b.run('saveTemplateEditor()')]);
  assert.equal(calls.filter(([url, method]) =>
    url === '/prompt-templates' && method === 'POST').length, 1);

  calls.length = 0;
  b.run('tplPop.list = [{id:"x",title:"t",text:"body"}]; tplPop.editing = null;');
  await Promise.all([b.run('deletePromptTemplate("x")'), b.run('deletePromptTemplate("x")')]);
  assert.equal(calls.filter(([url, method]) =>
    url === '/prompt-templates/x' && method === 'DELETE').length, 1);
});

test('模板按钮与浮层有可访问性标记', () => {
  const b = boot();
  const markup = b.run('composerHtml("conv", {hosted:false})');
  assert.match(markup, /aria-controls="tplpop"/);
  assert.match(markup, /aria-expanded="false"/);
  assert.match(html, /id="tplpop" hidden role="dialog"/);
  b.run('toggleTplPop(true)');
  assert.equal(b.node('tplbtn').dataset.attr_aria_expanded, 'true');
  b.run('toggleTplPop(false)');
  assert.equal(b.node('tplbtn').dataset.attr_aria_expanded, 'false');
});

test('模板浮层定位读取 visualViewport', () => {
  const b = boot();
  b.context.window.visualViewport = {width: 300, height: 400,
    offsetLeft: 10, offsetTop: 20};
  const rect = b.run('visibleViewportRect()');
  assert.equal(rect.width, 300);
  assert.equal(rect.height, 400);
  assert.equal(rect.left, 10);
  assert.equal(rect.top, 20);
});

test('定时睡眠预设支持 30/60/120/180 分钟', () => {
  const b = boot();
  const out = b.run('systimerHtml({})');
  for (const minutes of [30, 60, 120, 180]) {
    assert.match(out, new RegExp(`<option value="${minutes}">${minutes} 分钟</option>`));
  }
  assert.doesNotMatch(out, /value="15"/);
});

test('错误横幅按错误类型给出准确标题与重试倒计时', () => {
  const b = boot();
  assert.equal(b.run('apiErrorHead("network")'), '无法连接模型服务');
  assert.equal(b.run('apiErrorHead("rate_limit")'), '模型服务限流');
  const text = b.run(`apiErrorText({kind:"network",text:"Can't reach the API server (ENOTFOUND)",
    retry_attempt:2,max_retries:10,retry_in_ms:5000,ts:1000}, 1002)`);
  assert.match(text, /无法连接模型服务/);
  assert.match(text, /ENOTFOUND/);
  assert.match(text, /第 2\/10 次重试/);
  assert.match(text, /约 3 秒后继续/);
  const exhausted = b.run(`apiErrorText({kind:"server",text:"529 overloaded",
    retry_attempt:10,max_retries:10,ts:1000}, 1002)`);
  assert.match(exhausted, /已重试 10\/10 次/);
});

test('历史失败不再顶在当前会话头部', () => {
  const b = boot();
  assert.equal(b.run(`visibleApiError({state:"idle",
    last_api_error:{text:"old",ts:100}}, 250).text`), 'old');
  assert.equal(b.run(`visibleApiError({state:"idle",
    last_api_error:{text:"old",ts:100}}, 500)`), null);
  assert.equal(b.run(`visibleApiError({state:"working",
    last_api_error:{text:"retrying",ts:100}}, 500).text`), 'retrying');
  assert.equal(b.run('visibleApiError({state:"idle"}, 500)'), null);
});

test('活动胶囊只在工作中显示当前步骤与持续时间', () => {
  const b = boot();
  assert.equal(b.run(`activityText({state:"working",
    activity:{kind:"tool",label:"执行 Bash",tool:"Bash",since:100}}, 105)`),
    '执行 Bash · 5 秒');
  assert.equal(b.run(`activityText({state:"idle",
    activity:{kind:"tool",label:"执行 Bash",since:100}}, 105)`), '');
  assert.equal(b.run(`activityText({state:"working",
    activity:{kind:"retry",label:"模型服务重试中",attempt:3,max_retries:10,since:100}}, 103)`),
    '模型服务重试中（第 3/10 次） · 3 秒');
});

test('工具卡运行中默认展开，结果到达后自动收起', () => {
  const b = boot();
  b.run('convState.detail={state:"working",subagents:[]}');
  const running = b.run(`toolPartHtml({type:"tool",tool_use_id:"t3",name:"Bash",
    input_data:{command:"sleep 1"}})`);
  assert.match(running, /data-dkey="tool:t3:running"/);
  assert.match(running, /data-dkey="tool:t3:running" open/);
  assert.match(running, /运行中/);
  // 展开后要能看到完整参数，而不是只有会被省略的 summary
  assert.match(running, /tool-args/);
  assert.match(running, /&quot;command&quot;: &quot;sleep 1&quot;/);

  const done = b.run(`toolPartHtml({type:"tool",tool_use_id:"t3",name:"Bash",
    input_data:{command:"sleep 1"},result:{kind:"text",text:"ok"}})`);
  assert.match(done, /data-dkey="tool:t3"/);
  assert.doesNotMatch(done, /data-dkey="tool:t3" open/);
  assert.doesNotMatch(done, /:running/);
  assert.doesNotMatch(done, /tool-args/);

  // 用户运行中手动收起后，同一状态下仍尊重记忆
  b.run('detailsOpen["tool:t4:running"]=false');
  const closed = b.run(`toolPartHtml({type:"tool",tool_use_id:"t4",name:"Bash",
    input_data:{command:"x"}})`);
  assert.doesNotMatch(closed, /open/);

  // 完成后 key 回到历史卡，不继承运行中的展开状态
  const history = b.run(`toolPartHtml({type:"tool",tool_use_id:"t4",name:"Bash",
    input_data:{command:"x"},result:{kind:"text",text:"ok"}})`);
  assert.match(history, /data-dkey="tool:t4"/);
  assert.doesNotMatch(history, /open/);
});

test('同名工具组与 Agent 卡同样按运行中状态展开', () => {
  const b = boot();
  b.run('convState.detail={state:"working",subagents:[]}');
  const group = b.run(`toolGroupHtml([
    {type:"tool",tool_use_id:"a",name:"Bash",input_data:{command:"one"}},
    {type:"tool",tool_use_id:"b",name:"Bash",input_data:{command:"two"}}
  ])`);
  assert.match(group, /data-dkey="toolgroup:a:running"/);
  assert.match(group, /data-dkey="toolgroup:a:running" open/);

  const doneGroup = b.run(`toolGroupHtml([
    {type:"tool",tool_use_id:"a",name:"Bash",input_data:{command:"one"},
     result:{kind:"text",text:"1"}},
    {type:"tool",tool_use_id:"b",name:"Bash",input_data:{command:"two"},
     result:{kind:"text",text:"2"}}
  ])`);
  assert.match(doneGroup, /data-dkey="toolgroup:a"/);
  assert.doesNotMatch(doneGroup, /data-dkey="toolgroup:a" open/);

  const agent = b.run(`agentCardHtml({type:"tool",tool_use_id:"t5",name:"Agent",
    input_data:{description:"调研",subagent_type:"Explore"}})`);
  assert.match(agent, /data-dkey="agent:t5:running"/);
  assert.match(agent, /data-dkey="agent:t5:running" open/);
});

test('托管流式预览按 id 幂等合并，不重复追加累计文本', () => {
  const b = boot();
  b.run('applyStreamPart({id:"m1:0",kind:"thinking",phase:"start",job:"j1"})');
  b.run('applyStreamPart({id:"m1:0",kind:"thinking",phase:"delta",text:"你",job:"j1"})');
  b.run('applyStreamPart({id:"m1:0",kind:"thinking",phase:"delta",text:"你",job:"j1"})');
  assert.equal(b.run('liveParts.get("m1:0").text'), '你');
  b.run('applyStreamPart({id:"m1:0",kind:"thinking",phase:"delta",text:"你好",job:"j1"})');
  assert.equal(b.run('liveParts.get("m1:0").text'), '你好');
  // 更短的迟到事件不能把累计文本回退
  b.run('applyStreamPart({id:"m1:0",kind:"thinking",phase:"delta",text:"你",job:"j1"})');
  assert.equal(b.run('liveParts.get("m1:0").text'), '你好');

  b.run(`applyStreamPart({id:"m1:0",kind:"thinking",phase:"done",
    text:"你好",duration_ms:2500,job:"j1"})`);
  assert.equal(b.run('liveParts.get("m1:0").done'), true);
  assert.equal(b.run('thinkingDurations.get(thinkingKey("你好"))'), 3);
  // done 后迟到的 delta 直接忽略
  b.run('applyStreamPart({id:"m1:0",kind:"thinking",phase:"delta",text:"你好呀",job:"j1"})');
  assert.equal(b.run('liveParts.get("m1:0").text'), '你好');

  const html = b.run('thinkingHtml({type:"thinking",text:"你好"})');
  assert.match(html, /思考过程 · 思考了 3 秒/);
});

test('托管流式工具预览在完成后显示过滤参数', () => {
  const b = boot();
  b.run(`applyStreamPart({id:"toolu_1",kind:"tool",phase:"start",
    name:"Bash",tool_use_id:"toolu_1",job:"j1"})`);
  assert.equal(b.run('liveParts.get("toolu_1").done'), false);
  b.run(`applyStreamPart({id:"toolu_1",kind:"tool",phase:"done",
    name:"Bash",tool_use_id:"toolu_1",input:{command:"ls"},input_ok:true,job:"j1"})`);
  assert.equal(b.run('liveParts.get("toolu_1").input.command'), 'ls');
  assert.equal(b.run('liveParts.get("toolu_1").done'), true);
  assert.equal(b.run('liveParts.get("toolu_1").input_ok'), true);

  // 结束的 job 屏蔽迟到事件
  b.run('markJobEnded("j2")');
  b.run(`applyStreamPart({id:"late",kind:"thinking",phase:"start",job:"j2"})`);
  assert.equal(b.run('liveParts.has("late")'), false);

  b.run('clearLiveStream()');
  assert.equal(b.run('liveParts.size'), 0);
});

test('转录落盘后移除被正式 part 覆盖的流式预览', () => {
  const b = boot();
  b.run(`applyStreamPart({id:"toolu_1",kind:"tool",phase:"done",name:"Bash",
    tool_use_id:"toolu_1",input:{command:"ls"},input_ok:true,job:"j1"})`);
  b.run(`convState.msgs=[{role:"assistant",
    parts:[{type:"tool",tool_use_id:"toolu_1",name:"Bash"}]}]`);
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("toolu_1")'), false);

  const thought = "一段思考内容，超过四十个字符……需要足够的长度才能匹配正式卡。";
  b.run(`applyStreamPart({id:"m:0",kind:"thinking",phase:"done",
    text:${JSON.stringify(thought)},duration_ms:2000,job:"j1"})`);
  b.run(`convState.msgs=[{role:"assistant",
    parts:[{type:"thinking",text:${JSON.stringify(thought)}}]}]`);
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("m:0")'), false);
  assert.equal(b.run(`thinkingDurations.get(thinkingKey(${JSON.stringify(thought)}))`), 2);

  // 尚未落盘的预览不能被误删
  b.run(`applyStreamPart({id:"m:1",kind:"thinking",phase:"delta",
    text:"另一段完全不同的思考内容，用来确认短前缀不会误匹配。",job:"j1"})`);
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("m:1")'), true);
});

test('stream_part 事件进入 SSE 白名单', () => {
  assert.match(html, /"stream_part"/);
});

test('子代理会话只读：不装配发送框，可返回父会话', async () => {
  const sid = 'parent::agent-abc';
  const requests = [];
  const b = boot(async url => {
    requests.push(url);
    if (url === '/sessions/' + encodeURIComponent(sid))
      return response({id: sid, parent_id: 'parent', is_subagent: true, cwd: '/project',
        state: 'idle', selected_model: null, tokens: {}, tool_uses: {}, user_msgs: 0,
        assistant_msgs: 0, subagents: [], tasks: [], commands: []});
    if (url.startsWith('/sessions/' + encodeURIComponent(sid) + '/messages'))
      return response({size: 1, total: 1, end: 1, start: 0, has_more: false,
        messages: [{role: 'user', ts: 1, parts: [{type: 'text', text: '子代理任务'}]}]});
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = callback => { callback(); return 1; };
  b.run(`view={project:"/project",session:${JSON.stringify(sid)},new:false}; renderConversation(${JSON.stringify(sid)},true)`);
  for (let i = 0; i < 40; i++) await Promise.resolve();
  assert.match(b.node('main').innerHTML, /子代理会话（只读）/);
  assert.doesNotMatch(b.node('main').innerHTML, /id="sendbtn"/);
  assert.match(b.node('conv').innerHTML, /子代理任务/);
  assert.match(b.node('main').innerHTML, /id="openparent"/);
  b.node('openparent').onclick();
  assert.equal(b.run('view.session'), 'parent');
});

// 预览页（templates/preview.html）是自执行 IIFE：只注入它用到的最小 DOM
const previewHtml = fs.readFileSync(path.join(__dirname, '../templates/preview.html'), 'utf8');
const settle = async () => { for(let i=0;i<30;i++) await Promise.resolve(); };
function bootPreview(meta, text = '', windowExtra = {}){
  const source = previewHtml.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\r\n/g, '\n');
  const nodes = new Map(), created = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:'', hidden:true, href:'#', title:'',
      addEventListener(){}, appendChild(child){this.child = child;}});
    const el = nodes.get(id);
    if (!el.trackHTML) { let markup = ''; Object.defineProperty(el, 'innerHTML',
      {get: () => markup, set: value => {markup = value;}}); el.trackHTML = true; }
    return el;
  };
  const context = vm.createContext({document:{
      getElementById:node, title:'',
      createElement:tag=>{const el = {tagName:tag.toUpperCase(), attrs:{}, listeners:{},
        setAttribute(n, v){this.attrs[n] = v;},
        addEventListener(type, listener){(this.listeners[type] ||= []).push(listener);}};
        created.push(el); return el;},
    }, window:{confirm:()=>true, ...windowExtra}, location:{search:'?path=' + encodeURIComponent(meta.path)},
    URLSearchParams, fetch:async () => ({ok:true, status:200, json:async () => meta, text:async () => text}), console});
  vm.runInContext(localPaths, context);
  vm.runInContext(source, context);
  return {node, created};
}

test('预览页：音视频用 video/audio 内联播放，src 走 /fs 并保留真实文件名', async () => {
  const b = bootPreview({ok:true, kind:'media', mime:'video/mp4', name:'a b+1.mp4',
    size:5000000, path:'F:\\v\\a b+1.mp4'});
  await settle();
  const [video] = b.created;
  assert.equal(video.tagName, 'VIDEO');
  assert.equal(video.src, '/fs/F%3A/v/a%20b%2B1.mp4');
  assert.equal(video.controls, true);
  assert.equal(video.preload, 'metadata');
  assert.ok('playsinline' in video.attrs);
  assert.equal(b.node('pv-main').child, video);
  assert.equal(b.node('pv-raw').textContent, '下载');
  assert.match(b.node('pv-chip').textContent, /^视频 · /);

  const a = bootPreview({ok:true, kind:'media', mime:'audio/mpeg', name:'t.mp3',
    size:1, path:'F:\\v\\t.mp3'});
  await settle();
  const [audio] = a.created;
  assert.equal(audio.tagName, 'AUDIO');
  assert.equal(audio.src, '/fs/F%3A/v/t.mp3');
  assert.equal('playsinline' in audio.attrs, false);
  assert.match(a.node('pv-chip').textContent, /^音频 · /);
});

test('预览页：浏览器解不了码或读取失败时回退为提示与下载链接', async () => {
  for (const [code, text] of [[4, '无法播放'], [3, '无法播放'], [2, '读取文件失败']]) {
    const b = bootPreview({ok:true, kind:'media', mime:'video/quicktime', name:'c.mov',
      size:1, path:'F:\\v\\c.mov'});
    await settle();
    const [video] = b.created;
    video.error = {code};
    for (const listener of video.listeners.error) listener();
    assert.match(b.node('pv-main').innerHTML, new RegExp(text));
    assert.match(b.node('pv-main').innerHTML, /href="\/file\?path=F%3A%5Cv%5Cc\.mov&amp;download=1"/);
    assert.equal(b.node('pv-raw').textContent, '下载');
  }
});

test('预览页：空的媒体文件不建播放器，直接说明文件为空', async () => {
  // AI 刚建出文件还在写：浏览器只会报「无法播放」，对不上真实原因
  const b = bootPreview({ok:true, kind:'media', mime:'video/mp4', name:'empty.mp4',
    size:0, path:'F:\\v\\empty.mp4'});
  await settle();
  assert.equal(b.created.length, 0);
  assert.match(b.node('pv-main').innerHTML, /文件为空/);
  assert.match(b.node('pv-main').innerHTML, /href="\/file\?path=F%3A%5Cv%5Cempty\.mp4&amp;download=1"/);
});

test('预览页：meta 缺少 mime 时类型 chip 回落到「音视频」', async () => {
  const b = bootPreview({ok:true, kind:'media', name:'x.mp4', size:10, path:'F:\\v\\x.mp4'});
  await settle();
  assert.match(b.node('pv-chip').textContent, /^音视频 · /);
});

test('降噪标记：完成的工具卡可隐藏，未完成与交互类保持可见', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  const tool = p => b.run(`toolPartHtml(${JSON.stringify(p)})`);
  assert.match(tool({type:"tool",tool_use_id:"t1",name:"Bash",input:"ls",result:{kind:"text",text:"ok"}}),
    /<details class="tool-details[^>]*data-qhide="1"/);
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t2",name:"Bash",input:"ls"}), /data-qhide="1"/, '待结果');
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t3",name:"Bash",input:"ls",result:{is_error:true,text:"boom"}}),
    /data-qhide="1"/, '失败');
  b.run('convState.detail={state:"working",subagents:[]}');
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t4",name:"Read",input:{file_path:"a"}}), /data-qhide="1"/, '运行中');
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t5",name:"Agent",input:{description:"x"},result:{text:"report"}}),
    /data-qhide="1"/, 'Agent 卡');
  const group = parts => b.run(`toolGroupHtml(${JSON.stringify(parts)})`);
  const ok = {type:"tool",name:"Read",input:{},result:{kind:"text",text:"1"}};
  const bad = {type:"tool",name:"Read",input:{},result:{is_error:true,text:"x"}};
  assert.match(group([{...ok,tool_use_id:"a"},{...ok,tool_use_id:"b"}]), /<details class="tool-group"[^>]*data-qhide="1"/);
  assert.doesNotMatch(group([{...ok,tool_use_id:"a"},{...bad,tool_use_id:"b"}]), /<details class="tool-group"[^>]*data-qhide="1"/);
  assert.equal((tool({type:"tool_result",tool_use_id:"o1",content:"late result"}).match(/data-qhide="1"/g) || []).length,
    2, '成功的独立结果整体隐藏');
  assert.doesNotMatch(tool({type:"tool_result",tool_use_id:"o2",is_error:true,content:"late failure"}), /data-qhide="1"/);
  assert.match(tool({type:"tool_note",text:"备注"}), /data-qhide="1"/);
  assert.match(html, /body\.quiet \[data-qhide="1"\]\{display:none!important\}/);
  assert.match(html, /body\.quiet \.msg\[data-qempty\]\{display:none\}/);
  assert.equal((html.match(/body\.quiet [^{]*\{/g) || []).length, 2,
    '降噪只有这两条选择器，流式预览等其余元素不受影响');
});

test('降噪标记：只剩已完成工具调用的消息块整块隐藏', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  const html = parts => b.run(`convGroupHtml({role:"assistant",ts:0,parts:${JSON.stringify(parts)}})`);
  const done = {type:"tool",tool_use_id:"a",name:"Read",input:{},result:{kind:"text",text:"1"}};
  assert.match(html([done]), /class="msg assistant" data-qempty="1"/);
  assert.doesNotMatch(html([{type:"text",text:"结论"},done]), /data-qempty/);
  assert.doesNotMatch(html([{type:"tool",tool_use_id:"a",name:"Bash",input:{}}]), /data-qempty/, '运行中的工具');
  assert.doesNotMatch(html([{type:"tool",tool_use_id:"a",name:"Agent",input:{},result:{text:"report"}}]), /data-qempty/);
  assert.doesNotMatch(html([{type:"error",text:"boom"}]), /data-qempty/);
  assert.doesNotMatch(html([{type:"command",command:"/clear"}]), /data-qempty/, '命令气泡');
});

test('降噪开关：会话头按钮切换、仅会话视图生效、偏好跨视图保留、与沉浸独立', async () => {
  const b = boot(async url => {
    if(url === '/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',
      tokens:{},tool_uses:{},subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
    return response({});
  });
  const store = {};
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  await b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  assert.match(b.node('main').innerHTML, /id="quietbtn"[^>]*aria-pressed="false"/);
  const btn = b.node('quietbtn');
  b.node('main').classList.add('convview');
  btn.click();
  assert.equal(btn.dataset.attr_aria_pressed, 'true');
  assert.ok(btn.classList.contains('on'));
  assert.ok(b.context.document.body.classList.contains('quiet'), '会话视图开启降噪');
  assert.equal(store.quiet, '1');
  // 离开会话视图：降噪解除、偏好保留
  b.node('main').classList.remove('convview');
  b.run('applyQuiet()');
  assert.equal(b.context.document.body.classList.contains('quiet'), false);
  assert.equal(b.run('quietPref'), true);
  // 再次进入会话视图：按偏好恢复
  b.run('view={project:null,session:"sid",pending:false,hosted:false}; renderMain()');
  await flush();
  assert.ok(b.context.document.body.classList.contains('quiet'), '重回会话视图恢复降噪');
  assert.equal(b.context.document.body.classList.contains('zen'), false, '降噪不牵动沉浸');
  // 两者互相独立
  b.run('setZen(true)');
  assert.ok(b.context.document.body.classList.contains('quiet'));
  assert.ok(b.context.document.body.classList.contains('zen'), '可以同时开');
  b.node('quietbtn').click();
  assert.equal(b.context.document.body.classList.contains('quiet'), false);
  assert.equal(store.quiet, '0');
  assert.ok(b.context.document.body.classList.contains('zen'), '关闭降噪不牵动沉浸');
});

test('提醒开关：开启不再因权限被拒而中止，页面隐藏仍需权限才发通知', async () => {
  const store = {};
  let asked = 0;
  const Notification = {permission:'denied', requestPermission:async () => { asked++; return 'granted'; }};
  const notes = [];
  const b = boot(undefined, {Notification});
  b.context.Notification = Notification;
  b.context.alert = m => notes.push(m);
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  b.node('notifybtn').dispatchEvent({type:'click'});
  await flush();
  assert.equal(store.notify, '1', '开关先落盘');
  assert.equal(asked, 0, '已被拒绝时不再申请');
  assert.equal(notes.length, 1, '提示页面可见时仍有站内提示');
  assert.equal(b.run('alertOn()'), true);
  assert.equal(b.run('notifyOn()'), false, '没有权限就不发浏览器通知');
  assert.equal(b.node('notifybtn').textContent, '🔔');
  b.node('notifybtn').dispatchEvent({type:'click'});
  await flush();
  assert.equal(store.notify, '0');
  assert.equal(b.run('alertOn()'), false);
});

// 假 Web Audio：记录调用。state.running 控制新建的上下文是否直接可用，
// state.resumeRun 控制 resume() 之后是否转为运行（asyncResume 时在微任务里才翻转，
// 与真实浏览器一致）；resumeReject 模拟没有用户手势时启动被拒
function fakeAudio(){
  const calls = [];
  const state = {running: false, resumeRun: false, asyncResume: false, resumeReject: false};
  class Ctx{
    constructor(){ this.state = state.running ? 'running' : 'suspended'; this.currentTime = 0; this.destination = {}; calls.push(['new']); }
    resume(){
      calls.push(['resume']);
      if(state.resumeReject) return Promise.reject(new Error('NotAllowedError'));
      const flip = () => { if(state.resumeRun) this.state = 'running'; };
      return state.asyncResume ? Promise.resolve().then(flip) : (flip(), Promise.resolve());
    }
    advance(sec){ this.currentTime += sec; }
    createGain(){ calls.push(['gainNode']); return {gain:{setValueAtTime(v, t){calls.push(['gain', v, t]);},
      exponentialRampToValueAtTime(v, t){calls.push(['ramp', v, t]);}}, connect(n){calls.push(['gain.connect', n]);}}; }
    createOscillator(){ return {type: '', frequency:{setValueAtTime(v, t){calls.push(['freq', v, t]);}},
      connect(n){calls.push(['osc.connect', n]);}, start(t){calls.push(['start', t, this.type]);}, stop(t){calls.push(['stop', t]);}}; }
  }
  return {Ctx, calls, state};
}
// 提示音测试的公共夹具：内存 localStorage，setTimeout 换成可手动触发的数组
function soundBoot(store, audio, Notification){
  const b = boot(undefined, audio ? {AudioContext: audio.Ctx, Notification} : {Notification});
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  const timers = [];
  b.context.setTimeout = fn => {timers.push(fn); return timers.length;};
  return {b, timers};
}
const soundFreqs = (audio, from = 0) => audio.calls.slice(from).filter(c => c[0] === 'freq').map(c => c[1]);

test('提示音：三类事件音色不同，按音量输出，串行播放且待播有上限', () => {
  const store = {};
  const audio = fakeAudio();
  audio.state.running = true;
  const {b, timers} = soundBoot(store, audio);
  assert.equal(b.run('playChime("reply")'), true);
  assert.ok(soundFreqs(audio).includes(1046.5) && soundFreqs(audio).includes(1568), '新回复：C6 → G6');
  // 连发：当前音没播完的排在后面，排队期间不创建节点，待播最多 2 个
  const before = audio.calls.length;
  assert.equal(b.run('playChime("approval")'), true);
  assert.equal(b.run('chimeQueue.length'), 1, '上一个音还没播完，排在后面');
  assert.equal(audio.calls.length, before, '排队期间不创建任何节点');
  assert.equal(b.run('playChime("failed")'), true);
  assert.equal(b.run('chimeQueue.length'), 2);
  assert.equal(b.run('playChime("failed")'), false, '待播超过 2 个的丢弃');
  b.run('audioCtx.advance(5)');
  for(const fn of timers.splice(0)) fn();
  assert.ok(soundFreqs(audio).includes(1318.5), '当前音结束后播队首');
  b.run('audioCtx.advance(5)');
  for(const fn of timers.splice(0)) fn();
  assert.equal(b.run('chimeQueue.length'), 0);
  // 失败：A4 → D4，三角波
  let from = audio.calls.length;
  b.run('audioCtx.advance(5); playChime("failed")');
  assert.ok(soundFreqs(audio, from).includes(440) && soundFreqs(audio, from).includes(293.7), '失败：A4 → D4');
  const started = audio.calls.slice(from).filter(c => c[0] === 'start');
  assert.ok(started.length >= 6 && started.every(c => c[2] === 'triangle'), '失败的提示音用三角波');
  // 音量：低档的增益小于高档，高档的峰值不超过满幅的九成
  const peak = f => Math.max(...audio.calls.slice(f).filter(c => c[0] === 'gain' || c[0] === 'ramp').map(c => c[1]));
  store.notify_volume = 'low';
  from = audio.calls.length;
  b.run('audioCtx.advance(5); playChime("reply")');
  const low = peak(from);
  delete store.notify_volume;
  from = audio.calls.length;
  b.run('audioCtx.advance(5); playChime("reply")');
  const high = peak(from);
  assert.ok(low < high && low > 0, `低档 ${low} 应小于高档 ${high}`);
  assert.ok(high <= 0.9, `峰值 ${high} 不超过 0.9`);
});

test('提示音：开关关闭、未知类别、不支持或音频未启动时不播', async () => {
  const store = {notify_sound: '0'};
  const audio = fakeAudio();
  audio.state.running = true;
  const {b} = soundBoot(store, audio);
  assert.equal(b.run('playChime("reply")'), false, '开关关闭时不播');
  assert.equal(audio.calls.length, 0);
  assert.equal(b.run('playChime("reply", true)'), true, '试听不受开关限制');
  assert.equal(b.run('playChime("other")'), false, '未知类别不播');

  const bare = soundBoot({notify_sound: '1'}, null);
  assert.equal(bare.b.run('playChime("reply")'), false, '浏览器不支持时不播');
  assert.equal(bare.b.run('soundStateHint()'), '当前浏览器不支持提示音');

  const off = soundBoot({notify_sound: '1'}, fakeAudio());
  assert.equal(off.b.run('playChime("reply")'), false, '音频未启动时不播，也不谎报已播出');
  assert.equal(off.b.run('soundStateHint()'), '点一下页面或按试听以启用提示音');

  const late = fakeAudio();
  late.state.resumeRun = true;
  const {b: b2} = soundBoot({notify_sound: '1'}, late);
  assert.equal(b2.run('playChime("reply")'), false, '启动完成之前先按没播返回');
  await flush();
  assert.ok(soundFreqs(late).includes(1046.5), '启动成功后再播');
});

test('提示音：页面上的首次点击或按键只建一个音频上下文', () => {
  const audio = fakeAudio();
  const {b} = soundBoot({}, audio);
  b.documentListeners.pointerup[0]();
  b.documentListeners.keydown[0]();
  b.documentListeners.pointerup[0]();
  b.documentListeners.click[0]();      // iOS Safari 未必把 pointerup 算作手势，click / touchend 兜底
  b.documentListeners.touchend[0]();
  assert.equal(audio.calls.filter(c => c[0] === 'new').length, 1, '上下文是单例');
  assert.ok(audio.calls.filter(c => c[0] === 'resume').length >= 1, '未启动时尝试启动');

  const ready = fakeAudio();
  ready.state.running = true;
  const {b: b2} = soundBoot({}, ready);
  b2.documentListeners.pointerup[0]();
  assert.equal(b2.run('soundStateHint()'), '', '已启动后不再提示');
});

test('提示音：音频未启动时的事件排队等启动，恢复后按序播且不叠音；启动被拒则清空', async () => {
  const audio = fakeAudio();
  Object.assign(audio.state, {resumeRun: true, asyncResume: true});
  const {b, timers} = soundBoot({notify: '1'}, audio);
  const r = ['reply', 'approval', 'failed', 'reply'].map(k => b.run(`playChime("${k}")`));
  assert.deepEqual(r, [false, false, false, false], '启动完成前一律按没播返回');
  assert.equal(audio.calls.filter(c => c[0] === 'resume').length, 1, '只发起一次启动');
  await flush();
  assert.ok(soundFreqs(audio).includes(1046.5), '恢复后先播第一个');
  assert.ok(!soundFreqs(audio).includes(1318.5), '第二个不与第一个叠在一起');
  assert.equal(b.run('chimeQueue.length'), 1);
  b.run('audioCtx.advance(5)');
  for(const fn of timers.splice(0)) fn();
  assert.ok(soundFreqs(audio).includes(1318.5), '前一个结束后播下一个');
  assert.ok(!soundFreqs(audio).includes(440), '待播超过 2 个的丢弃');

  const denied = fakeAudio();
  denied.state.resumeReject = true;
  const {b: b2} = soundBoot({notify: '1'}, denied);
  b2.run('playChime("reply"); playChime("approval")');
  await flush();
  assert.equal(b2.run('chimeQueue.length'), 0, '启动被拒时清空待播，不留死项');
  assert.equal(b2.run('chimeResuming'), false);
  Object.assign(denied.state, {resumeReject: false, resumeRun: true});
  b2.run('playChime("failed")');
  await flush();
  assert.ok(soundFreqs(denied).includes(440), '之后仍能重新发起启动');
});

test('提示音：音频未启用或不支持时，提醒按钮的悬停提示说明原因', async () => {
  const store = {notify: '1'};
  const bare = soundBoot(store, null);
  bare.b.context.Notification = {permission: 'granted'};
  bare.b.run('updateNotifyBtn()');
  assert.ok(bare.b.node('notifybtn').title.includes('当前浏览器不支持提示音'));
  const audio = fakeAudio();
  const {b} = soundBoot(store, audio);
  b.context.Notification = {permission: 'granted'};
  b.run('updateNotifyBtn()');
  assert.ok(b.node('notifybtn').title.includes('点一下页面或按试听以启用提示音'), '还没点过页面时说明怎么启用');
  assert.equal(audio.calls.length, 0, '算提示时不提前创建音频上下文');
  audio.state.resumeRun = true;
  b.documentListeners.click[0]();
  await flush();
  assert.ok(!b.node('notifybtn').title.includes('点一下页面'), '启动后提示消失');

  // 页面上已经有过操作时，上下文一创建就是运行态：不经 resume 也要撤掉提示
  const ready = fakeAudio();
  ready.state.running = true;
  const {b: b3} = soundBoot(store, ready);
  b3.context.Notification = {permission: 'granted'};
  b3.run('updateNotifyBtn()');
  assert.ok(b3.node('notifybtn').title.includes('点一下页面'), '创建上下文之前仍提示');
  b3.documentListeners.pointerup[0]();
  assert.ok(!b3.node('notifybtn').title.includes('点一下页面'), '一点页面提示就撤掉');
});

test('提示音：待审批与失败经提醒播各自的音色，开启提醒的点击会启动音频', async () => {
  const audio = fakeAudio();
  audio.state.resumeRun = true;   // 点击是一次有效的用户手势
  const Notification = {permission: 'granted', requestPermission: async () => 'granted'};
  const {b} = soundBoot({notify: '0'}, audio, Notification);
  b.context.alert = () => { throw Error('不应弹提示'); };
  b.context.Notification = Notification;
  b.node('notifybtn').dispatchEvent({type: 'click'});
  await flush();
  assert.equal(audio.calls.filter(c => c[0] === 'new').length, 1, '开启提醒时创建音频上下文');
  assert.equal(b.run('audioCtx.state'), 'running');
  b.run('toasts.length=0; notifyCooldown.clear(); view={project:"/p",session:null,new:false}');
  b.context.document.hidden = false;
  b.run(`maybeNotify(${JSON.stringify({type:'interaction_pending', session:'a', data:{id:'p1'}})})`);
  b.run('audioCtx.advance(5)');
  b.run(`maybeNotify(${JSON.stringify({type:'hosted_turn_done', session:'b', data:{status:'failed', job:'j1'}})})`);
  const f = soundFreqs(audio);
  assert.ok(f.includes(1318.5), '待审批播三连音');
  assert.ok(f.includes(440) && f.includes(293.7), '失败播下行双音');
});

test('站内提示：页面可见时走提示条，当前会话不提示；页面隐藏仍走浏览器通知', () => {
  const store = {};
  const created = [];
  function Notification(title, opts){ created.push([title, opts.tag]); this.close = () => {}; }
  Notification.permission = 'granted';
  const b = boot(undefined, {Notification});
  b.context.Notification = Notification;
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  store.notify = '1';
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"}]; toasts.length=0; notifyCooldown.clear(); ' +
    'view={project:"/p",session:"a",new:false}');
  const reply = (sid, n) => JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+n, last:'好了', duration:120}});
  b.context.document.hidden = false;
  b.run(`maybeNotify(${reply('a', 1)})`);
  assert.equal(b.run('toasts.length'), 0, '正开着的会话不提示');
  b.run(`maybeNotify(${reply('b', 2)})`);
  assert.equal(b.run('toasts.length'), 1);
  assert.equal(b.run('toasts[0].sid'), 'b');
  assert.equal(b.run('toasts[0].kind'), 'reply');
  assert.equal(created.length, 0, '页面可见时不发浏览器通知');
  b.run(`maybeNotify(${JSON.stringify({type:'turn_finished', session:'b', data:{id:'short', last:'快', duration:5}})})`);
  assert.equal(b.run('toasts.length'), 1, '短于阈值的回合不提示');
  b.run(`maybeNotify(${reply('b', 2)})`);
  assert.equal(b.run('toasts.length'), 1, '两路重复投递在 5 秒冷却内不重复');
  b.context.document.hidden = true;
  b.run(`maybeNotify(${reply('a', 3)})`);
  assert.equal(created.length, 1, '页面隐藏时当前会话的事件仍发浏览器通知');
  store.notify = '0';
  b.context.document.hidden = false;
  b.run(`maybeNotify(${reply('b', 4)})`);
  assert.equal(b.run('toasts.length'), 1, '开关关闭时不提示');
});

test('提示音：待播期间音频被挂起时丢弃队列，不留死项', () => {
  const store = {};
  const audio = fakeAudio();
  audio.state.running = true;
  const {b, timers} = soundBoot(store, audio);
  b.run('playChime("reply"); playChime("approval"); playChime("failed")');
  assert.equal(b.run('chimeQueue.length'), 2);
  audio.state.resumeRun = false;
  b.run('audioCtx.state = "suspended"; audioCtx.advance(5)');
  for(const fn of timers.splice(0)) fn();
  assert.equal(b.run('chimeQueue.length'), 0, '挂起后队列清空');
  assert.equal(timers.length, 0, '不再排定时器');
  assert.equal(b.run('playChime("reply")'), false, '挂起期间不谎报已播');
});

test('提示音：页面可见与隐藏都播，隐藏时的通知在播出后才静音', () => {
  const store = {notify: '1'};
  const audio = fakeAudio();
  audio.state.running = true;
  const created = [];
  function Notification(title, opts){ created.push([title, opts.tag, opts.silent]); this.close = () => {}; }
  Notification.permission = 'granted';
  const {b} = soundBoot(store, audio, Notification);
  b.context.Notification = Notification;
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"}]; toasts.length=0; notifyCooldown.clear(); ' +
    'view={project:"/p",session:"a",new:false}');
  const reply = (sid, n, duration = 120) =>
    JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+n, last:'好了', duration}});
  const nodes = () => audio.calls.filter(c => c[0] === 'gainNode').length;
  b.context.document.hidden = false;
  b.run(`maybeNotify(${reply('b', 1)})`);
  assert.ok(soundFreqs(audio).includes(1046.5), '页面可见时也播提示音');
  assert.equal(created.length, 0, '可见时仍不发浏览器通知');
  const played = nodes();
  b.run(`maybeNotify(${reply('a', 2)})`);
  b.run(`maybeNotify(${reply('b', 3, 5)})`);
  b.run(`maybeNotify(${reply('b', 1)})`);
  assert.equal(nodes(), played, '正开着的会话、短回合、冷却内的重复都不播');
  store.notify = '0';
  b.run(`maybeNotify(${reply('a', 4)})`);
  assert.equal(nodes(), played, '提醒关闭时不播');
  store.notify = '1';
  b.context.document.hidden = true;
  b.run(`maybeNotify(${reply('a', 5)})`);
  assert.equal(created.length, 1, '页面隐藏时发浏览器通知');
  assert.equal(created[0][2], true, '提示音播出后通知静音，不与提示音叠在一起');

  // 刷新后还没点过页面：音频上下文挂起，事件到达时不出声
  const off = fakeAudio();
  const later = [];
  function N2(title, opts){ later.push([title, opts.tag, opts.silent]); this.close = () => {}; }
  N2.permission = 'granted';
  const {b: b2} = soundBoot({notify: '1'}, off, N2);
  b2.context.Notification = N2;
  b2.context.document.hidden = true;
  b2.run(`maybeNotify(${reply('a', 1)})`);
  assert.equal(later.length, 1);
  assert.ok(!later[0][2], '没播出来时通知保留系统声音');
});

test('系统浮层：提示音开关、音量与试听', () => {
  const store = {};
  const audio = fakeAudio();
  audio.state.running = true;
  const {b} = soundBoot(store, audio);
  assert.ok(b.run('soundSettingsHtml()').includes('点一下页面'), '还没有音频上下文时提示怎么启用');
  b.run('unlockAudio()');   // 真实流程里，打开浮层的那次点击已经创建了音频上下文
  const html = b.run('soundSettingsHtml()');
  assert.ok(html.includes('id="notifysound"') && html.includes('checked'), '提示音默认开启');
  assert.ok(/value="high"[^>]*selected/.test(html), '音量默认是高');
  for(const k of ['reply', 'approval', 'failed']) assert.ok(html.includes(`data-chime="${k}"`), `有 ${k} 的试听`);
  assert.ok(!html.includes('点一下页面'), '音频已启动时不显示启用提示');
  assert.ok(b.run('sysPopHtml({cpu_percent: 0})').includes('id="notifysound"'), '系统浮层里出现提示音设置');
  store.notify_sound = '0';
  assert.ok(!b.run('soundSettingsHtml()').includes('checked'), '关闭后不再勾选');

  const pop = b.node('syspop');
  store.notify_sound = '1';
  pop.dispatchEvent({type: 'change', target: {id: 'notifysound', checked: false}});
  assert.equal(store.notify_sound, '0');
  pop.dispatchEvent({type: 'change', target: {id: 'notifysound', checked: true}});
  assert.equal(store.notify_sound, '1');
  pop.dispatchEvent({type: 'change', target: {id: 'notifyvol', value: 'low'}});
  assert.equal(store.notify_volume, 'low');

  // 试听不受提醒开关与提示音开关限制
  store.notify = '0';
  store.notify_sound = '0';
  pop.dispatchEvent({type: 'click', target: {closest: sel => sel === '[data-chime]' ? {dataset: {chime: 'approval'}} : null}});
  assert.ok(soundFreqs(audio).includes(1318.5), '试听播出对应的音色');

  const {b: b2} = soundBoot({}, fakeAudio());
  assert.ok(b2.run('soundSettingsHtml()').includes('点一下页面或按试听以启用提示音'), '音频未启动时提示怎么启用');
});

test('提示条：渲染到 body 顶层、最多 3 条、到期消失、点击跳转', async () => {
  const store = {notify:'1'};
  const b = boot(frontendFetch);
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"},' +
    '{id:"c",title:"丙",project:"/p"},{id:"d",title:"丁",project:"/p"}]; toasts.length=0; notifyCooldown.clear(); ' +
    'view={project:null,session:null,new:false}');
  b.context.document.hidden = false;
  let n = 0;
  for(const sid of ['a','b','c','d'])
    b.run(`maybeNotify(${JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+(++n), last:'完成', duration:120}})})`);
  assert.equal(b.run('toasts.length'), 3, '最多叠 3 条');
  assert.equal(b.node('toasts').hidden, false);
  assert.equal((b.node('toasts').innerHTML.match(/class="toast /g) || []).length, 3);
  assert.doesNotMatch(b.node('toasts').innerHTML, /甲/, '最旧的被移除');
  assert.match(b.node('toasts').innerHTML, /class="toast reply" data-sid="d"/);
  b.node('toasts').dispatchEvent({type:'click', target:{dataset:{sid:'d'}, closest:() => null}});
  await flush();
  assert.equal(b.run('view.session'), 'd', '点击跳到对应会话');
  b.run('dismissToasts(Date.now() + 7000)');
  assert.equal(b.node('toasts').hidden, true, '到期后消失');
  // 关掉提醒开关：已经显示的提示条立即消失
  const again = {type:'turn_finished', session:'b', data:{id:'t9', last:'又完成', duration:120}};
  b.run(`maybeNotify(${JSON.stringify(again)})`);
  assert.equal(b.node('toasts').hidden, false);
  b.node('notifybtn').dispatchEvent({type:'click'});
  await flush();
  assert.equal(b.run('toasts.length'), 0);
  assert.equal(b.node('toasts').hidden, true);
  assert.match(html, /<div id="toasts"[^>]*aria-live="polite"/);
});

test('提示条：可用高度不够时从最旧的起整条移除，不遮会话头', () => {
  const b = boot();
  b.context.localStorage = {getItem:k => k === 'notify' ? '1' : null, setItem(){}};
  const box = b.node('toasts');
  const count = () => (box.innerHTML.match(/class="toast /g) || []).length;
  // 每条 60px、间距 8px，贴着容器底部排列。scrollHeight 故意多出 6px：真实浏览器里
  // 入场过渡的位移会被算进滚动高度，不能拿它判断叠不叠得下
  Object.defineProperty(box, 'children', {get: () => Array.from({length: count()}, (_, i) =>
    ({offsetTop: box.clientHeight - 68 * (count() - i), offsetHeight: 60}))});
  Object.defineProperty(box, 'scrollHeight', {get: () => count() * 68 - 8 + 6});
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"},{id:"c",title:"丙",project:"/p"},' +
    '{id:"d",title:"丁",project:"/p"},{id:"e",title:"戊",project:"/p"},{id:"f",title:"己",project:"/p"}]; ' +
    'view={project:null,session:null,new:false}');
  b.context.document.hidden = false;
  const push = sid => b.run(`maybeNotify(${JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+sid, last:'完成', duration:120}})})`);
  box.clientHeight = 132;   // 刚好放得下两条（60 + 8 + 60）
  ['a', 'b', 'c'].forEach(push);
  assert.equal(b.run('toasts.length'), 2, '放得下两条：入场位移不算数');
  assert.equal(b.run('toasts[0].sid'), 'b', '最旧的被移除');
  b.run('toasts.length = 0');
  box.clientHeight = 100;   // 放不下两条
  ['d', 'e', 'f'].forEach(push);
  assert.equal(b.run('toasts.length'), 1, '只放得下一条');
  assert.equal(b.run('toasts[0].sid'), 'f', '留下最新的');
  // 顶部的会话头始终留出来，但至少容得下一条：宽屏按默认间距，窄屏再扣掉键盘高度
  assert.match(html, /#toasts\{[^}]*max-height:max\(76px, calc\(100% - var\(--toast-bottom,16px\) - var\(--toast-reserve,120px\)\)\)/);
  assert.match(html, /#toasts\{[^}]*max-height:max\(76px, calc\(100% - var\(--keyboard-height,0px\) - var\(--toast-bottom,16px\)/);
});

test('提示条位置：会话视图里让出发送区高度，列表页用默认间距', () => {
  const b = boot();
  const style = {setProperty(k, v){this[k] = v;}};
  b.context.document.documentElement = {style};
  b.context.document.querySelector = () => ({getBoundingClientRect: () => ({height:132})});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '140px');
  // 量得到坐标时按"键盘之上那条边到发送区顶边"算，发送区上方浮着的状态胶囊一并让开
  b.context.window.innerHeight = 800;
  b.context.document.querySelector = sel => ({getBoundingClientRect: () => sel.endsWith('.composer-status')
    ? {top:640, height:26} : {top:686, height:88}});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '168px');   // 800 - 0 - 640 + 8
  b.context.document.querySelector = () => ({getBoundingClientRect: () => ({top:686, height:88})});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '122px');   // 胶囊收起：800 - 0 - 686 + 8
  b.context.window.getComputedStyle = () => ({getPropertyValue: () => '300px'});
  b.context.document.querySelector = () => ({getBoundingClientRect: () => ({top:191, height:88})});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '317px');   // 键盘 300px：800 - 300 - 191 + 8
  delete b.context.window.getComputedStyle;
  b.context.document.querySelector = () => null;
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '16px');
  assert.match(html, /#toasts\{position:fixed[^}]*bottom:var\(--toast-bottom,16px\)/);
  assert.match(html, /#toasts\{[^}]*bottom:calc\(var\(--keyboard-height,0px\) \+ var\(--toast-bottom,16px\)\)/);
});

test('子代理用量：上下文提示与概览列出子代理，全为 0 时不显示', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  b.run('applySessionDetail({id:"sid",state:"idle",context_tokens:12000,tokens:{input:100,output:200,cache_read:50},' +
    'subagent_tokens:{input:1000,output:3000,cache_read:0},subagents:[],tasks:[]})');
  assert.match(b.node('tokchip').title, /子代理 输入 1\.0k 输出 3\.0k 缓存读 0$/);
  assert.match(b.node('overviewwrap').innerHTML, /子代理 输入 <b>1\.0k<\/b> 输出 <b>3\.0k<\/b> 缓存读 <b>0<\/b>/);
  const none = boot();
  none.run('convState.detail={state:"idle",subagents:[]}');
  none.run('applySessionDetail({id:"sid",state:"idle",context_tokens:12000,tokens:{input:100,output:200,cache_read:50},' +
    'subagent_tokens:{input:0,output:0,cache_read:0},subagents:[],tasks:[]})');
  assert.doesNotMatch(none.node('tokchip').title, /子代理/);
  assert.doesNotMatch(none.node('overviewwrap').innerHTML, /子代理 输入/);
});

test('输出口径：概览摘要与项目输出合计都是主对话加子代理', () => {
  const b = boot();
  assert.match(b.run('overviewSummary({tokens:{output:200},subagent_tokens:{output:3000}})'), /输出 3\.2k tok/);
  assert.match(b.run('overviewSummary({tokens:{output:200}})'), /输出 200 tok/);
  const list = boot(frontendFetch);
  list.run('sessions=[{id:"a",title:"A",project:"/p",state:"idle",tokens:{output:10},subagent_tokens:{output:5}},' +
    '{id:"b",title:"B",project:"/p",state:"idle",tokens:{output:20}}]; navigate({project:"/p",session:null})');
  // listmeta 沿用现有格式“<项目路径> · <N> 会话 · 输出合计 X tok”，只核对合计
  assert.match(list.node('listmeta').textContent, /输出合计 35 tok/);
});

test('提示条：显示期间用 ResizeObserver 盯着发送区与状态胶囊', () => {
  const b = boot();
  b.context.localStorage = {getItem:k => k === 'notify' ? '1' : null, setItem(){}};
  const instances = [];
  b.context.ResizeObserver = class {
    constructor(callback){ this.callback = callback; this.targets = []; instances.push(this); }
    observe(el){ this.targets.push(el); }
    disconnect(){ this.targets.length = 0; }
  };
  const style = {setProperty(k, v){this[k] = v;}};
  b.context.document.documentElement = {style};
  b.context.window.innerHeight = 800;
  let composerTop = 686;
  const composer = {getBoundingClientRect: () => ({top: composerTop, height: 88})};
  const pill = {getBoundingClientRect: () => ({top: 640, height: 26})};
  b.context.document.querySelector = sel => sel.endsWith('.composer-status') ? pill : composer;
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"}]; ' +
    'view={project:null,session:null,new:false}');
  b.context.document.hidden = false;
  const ev = sid => JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+sid, last:'完成', duration:120}});
  b.run(`maybeNotify(${ev('a')})`);
  assert.equal(instances.length, 1, '有提示条时才建观察器');
  assert.deepEqual(instances[0].targets, [composer, pill], '发送区与状态胶囊都被盯上');
  assert.equal(style['--toast-bottom'], '168px');   // 800 - min(686, 640) + 8
  // 发送区长高（状态胶囊显隐同理）：回调一来就重算
  composerTop = 620;
  instances[0].callback();
  assert.equal(style['--toast-bottom'], '188px');
  // 会话视图整体重画换了节点：改盯新节点
  const rebuilt = {getBoundingClientRect: () => ({top: 686, height: 88})};
  b.context.document.querySelector = sel => sel.endsWith('.composer-status') ? pill : rebuilt;
  b.run(`maybeNotify(${ev('b')})`);
  assert.equal(instances.length, 1, '复用同一个观察器');
  assert.deepEqual(instances[0].targets, [rebuilt, pill]);
  // 提示条清空后不再盯
  b.run('toasts.length = 0; renderToasts()');
  assert.deepEqual(instances[0].targets, []);
  assert.equal(b.run('toastResizeTargets.length'), 0);
});

test('提示条：只有新入场的提示条对读屏可播报', () => {
  const b = boot();
  b.context.localStorage = {getItem:k => k === 'notify' ? '1' : null, setItem(){}};
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"}]; toasts.length=0; notifyCooldown.clear(); ' +
    'view={project:null,session:null,new:false}');
  b.context.document.hidden = false;
  const ev = sid => JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+sid, last:'完成', duration:120}});
  b.run(`maybeNotify(${ev('a')})`);
  assert.match(b.node('toasts').innerHTML, /class="toast reply" data-sid="a"[^>]*role="status"/);
  b.run(`maybeNotify(${ev('b')})`);
  const markup = b.node('toasts').innerHTML;
  // 容器是常驻的礼貌播报区；重写回来的旧条对辅助技术隐藏，只有新入场的那条会被播报
  assert.match(markup, /class="toast reply" data-sid="a" aria-hidden="true"/);
  assert.match(markup, /class="toast reply" data-sid="b"[^>]*role="status"/);
  assert.equal((markup.match(/role="status"/g) || []).length, 1);
  assert.match(html, /<div id="toasts"[^>]*aria-live="polite"/);
});

test('fmtTok：十亿以上用 B', () => {
  const b = boot();
  assert.equal(b.run('fmtTok(1e9)'), '1.00B');
  assert.equal(b.run('fmtTok(12345678901)'), '12.35B');
  assert.equal(b.run('fmtTok(999e6)'), '999.0M');
  assert.equal(b.run('fmtTok(0)'), '0');
});

const usageFixture = {today:'2026-12-06', first_day:'2026-12-04', pending:0,
  days:[{day:'2026-12-04',input:10,output:1,cache_read:30,cache_creation:10,messages:2},
        {day:'2026-12-05',input:20,output:2,cache_read:0,cache_creation:20,messages:1},
        {day:'2026-12-06',input:70,output:7,cache_read:0,cache_creation:0,messages:3}],
  // 三张表是同一批数据的不同分组，合计必须一致：(100, 10, 30, 30, 6)
  models:[{model:'gpt-6.2-sol',input:90,output:9,cache_read:0,cache_creation:0,messages:4},
          {model:'glm-5.4',input:10,output:1,cache_read:30,cache_creation:30,messages:2}],
  projects:[{project:'/p/a',input:100,output:10,cache_read:30,cache_creation:30,messages:6}]};
const usageFetch = (calls, data) => async url => {
  calls.push(url);
  if(url.startsWith('/usage')) return response(data);
  if(url === '/sessions') return response([]);
  return response({});
};

test('用量面板：命中率与合计', () => {
  const b = boot();
  assert.equal(b.run('usageHit({input:25,cache_read:75,cache_creation:0})'), 0.75);
  assert.equal(b.run('usageHit({input:0,cache_read:0,cache_creation:0})'), null, '没有提示词就没有命中率');
  assert.deepEqual({...b.run('usageTotals([{input:1,output:2,cache_read:3,cache_creation:4,messages:5},' +
    '{input:10,output:20,cache_read:30,cache_creation:40,messages:50}])')},
    {input:11,output:22,cache_read:33,cache_creation:44,messages:55});
  assert.equal(b.run('usagePct(null)'), '–');
  assert.equal(b.run('usagePct(0.784)'), '78%');
});

test('用量面板：路由与入口', () => {
  const b = boot();
  b.context.setTimeout = () => 0;   // 默认 fetch 失败后每 10 秒重试，真实定时器会让进程无法退出
  b.context.clearTimeout = () => {};
  assert.equal(b.run('routePath({usage:true,project:null,session:null,new:false})'), '/usage');
  assert.equal(b.run('parseRoute("/usage").usage'), true);
  assert.equal(b.run('parseRoute("/usage/x")'), null);
  b.node('usagebtn').click();
  assert.equal(b.run('view.usage'), true);
  assert.equal(b.location.pathname, '/usage');
  assert.equal(b.node('main').classList.contains('convview'), false);
});

test('用量面板：概览、图例与三张表', async () => {
  const calls = [];
  const b = boot(usageFetch(calls, usageFixture));
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.deepEqual(calls, ['/usage/stats?days=14'], '默认取最近 14 天');
  const markup = b.node('main').innerHTML;
  assert.match(markup, /<section class="usage" id="usage">/);
  assert.match(markup, /<span>命中率<\/span><b>19%<\/b>/, '30 ÷ (100 + 30 + 30)');
  for(const [label, value] of [['输入', '100'], ['输出', '10'], ['缓存读', '30'], ['缓存写', '30'], ['消息', '6']])
    assert.ok(markup.includes(`<span>${label}</span><b>${value}</b>`), label);
  assert.match(markup, /<i class="us1"><\/i>缓存读<\/span><span><i class="us2"><\/i>缓存写<\/span><span><i class="us3"><\/i>未命中输入/);
  assert.match(markup, /id="usagestate">统计完成</);
  assert.match(markup, /<h3>按天<\/h3>[\s\S]*<h3>按模型<\/h3>[\s\S]*<h3>按项目<\/h3>/);
  assert.match(markup, /<th scope="row">12-04<\/th><td class="ucell-bar"><span class="ubar" tabindex="0" role="img" aria-label="[^"]*" data-tip="30 缓存读 · 60%\n10 缓存写 · 20%\n10 未命中输入 · 20%" style="width:71\.43%"><span class="ubar-in"><i class="us1" style="width:60\.00%"><\/i><i class="us2" style="width:20\.00%"><\/i><i class="us3" style="width:20\.00%"><\/i><\/span><\/span><\/td><td class="unum">10<\/td><td class="unum u-opt">1<\/td><td class="unum">30<\/td><td class="unum u-opt">10<\/td><td class="unum"><span class="umeter"><i style="width:60%"><\/i><\/span>60%<\/td>/,
    '条形长度是相对本表最大值的比例、三段是占比，数值为 0 的段不画；悬停提示数值在前');
  assert.match(markup, /<th scope="row">12-05<\/th>[\s\S]*?<i class="us2" style="width:50\.00%"><\/i><i class="us3" style="width:50\.00%"><\/i>/);
  assert.doesNotMatch(markup.match(/<th scope="row">12-05<\/th>[\s\S]*?<\/tr>/)[0], /us1/, '缓存读为 0 不画');
  assert.match(markup, /<th scope="row">12-06<\/th>[\s\S]*?style="width:100\.00%"/, '最大的一天占满');
  assert.match(markup, /<span class="umeter"><i style="width:60%"><\/i><\/span>60%/);
  assert.match(markup, /<span class="umeter"><i style="width:0%"><\/i><\/span>0%/);
  assert.ok(markup.indexOf('12-06') < markup.indexOf('12-05') && markup.indexOf('12-05') < markup.indexOf('12-04'),
    '按天最近的在最上面');
  assert.ok(markup.indexOf('gpt-6.2-sol') < markup.indexOf('glm-5.4'), '按模型按输入量降序');
  assert.match(markup, /<th scope="col" class="u-opt">输出<\/th>/, '手机上隐藏次要列');
  // 定时刷新会再次走到 renderMain：保留现有内容，不重复取数
  b.run('renderMain()');
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(b.node('main').innerHTML, markup);
});

test('用量面板：统计中与取数失败都有提示', async () => {
  const busy = boot(usageFetch([], {...usageFixture, pending:3}));
  busy.context.setTimeout = () => 0;
  busy.context.clearTimeout = () => {};
  busy.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.match(busy.node('main').innerHTML, /统计中：还有 3 个会话未补齐/);
  const broken = boot(async () => ({ok:false, status:503, json:async () => ({})}));
  broken.context.setTimeout = () => 0;
  broken.context.clearTimeout = () => {};
  broken.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.match(broken.node('main').innerHTML, /用量数据取不到：HTTP 503/);
});

test('用量面板：切换时间范围会重新取数并记住', async () => {
  const calls = [], store = {usage_range:'30'};
  const b = boot(usageFetch(calls, usageFixture));
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.deepEqual(calls, ['/usage/stats?days=30'], '沿用上次选的范围');
  assert.equal(b.node('usrange').value, '30');
  const dropdown = b.node('usrange').onchange;
  b.node('usrange').value = 'all';
  b.node('usrange').onchange();
  await flush();
  assert.equal(calls[1], '/usage/stats', '全部不加参数');
  assert.equal(b.run('usageRange'), 'all');
  assert.equal(store.usage_range, 'all', '记住选择');
  // 两个范围取回的是同一份数据：面板不重画，下拉还是用户刚选的那个节点，不会被旧范围的标记顶回去
  assert.equal(b.node('usrange').value, 'all');
  assert.equal(b.node('usrange').onchange, dropdown, '下拉不重建');
});

test('用量面板：样式遵循图表规范', () => {
  assert.match(html, /\.usage\{[^}]*--viz1:#257de0;--viz2:#f47230;--viz3:#00b894/);
  assert.match(html, /--viz1:#338ced;--viz2:#e76624;--viz3:#00a888/, '深色背景另选一组');
  assert.match(html, /\.ubar-in\{[^}]*height:8px[^}]*gap:2px|\.ubar-in\{[^}]*gap:2px[^}]*height:8px/);
  assert.match(html, /\.utable (th|td),\.utable (th|td)\{[^}]*tabular-nums/);
  assert.match(html, /\.utable thead th:nth-child\(2\),\.utable td\.ucell-bar\{text-align:left\}/, '条形从左边基线起画');
  // 手机上隐藏次要列的同时收紧列距、条形列与计量条：按天表不用横向滑动就能看到命中率
  const narrow = html.match(/@media\(max-width:768px\)\{\s*\.u-opt\{display:none\}([^}]*)\}([^}]*)\}([^}]*)\}/);
  assert.ok(narrow && /padding-right:8px/.test(narrow[1]) && /width:auto;min-width:72px/.test(narrow[2])
    && /width:36px/.test(narrow[3]), '窄屏规则：列距 8px、条形列最小 72px、计量条 36px');
  assert.doesNotMatch(html, /\.utable th:first-child,\.utable thead th\{text-align:left\}/, '数字表头与数据一样靠右');
  assert.match(html, /<div id="viztip" role="tooltip" hidden><\/div>/);
  assert.match(html, /body\.insession #notifybtn,body\.insession #sysbtn,body\.insession #usagebtn,\s*body\.insession #profbtn\{display:none!important\}/);
});

test('用量面板：条形悬停与聚焦显示同一份提示，监听只挂在面板节点上', async () => {
  const b = boot(usageFetch([], usageFixture));
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  const panel = b.node('usage'), tip = b.node('viztip');
  // main 上不挂 focusin 是队列浮层「只在点击时展开」的回归前提，提示框的监听挂在面板自己身上
  assert.equal((b.node('main').listeners.focusin || []).length, 0);
  assert.equal((panel.listeners.pointerover || []).length, 1);
  assert.equal((panel.listeners.focusin || []).length, 1);
  const text = '30 缓存读 · 60%\n10 缓存写 · 20%';
  const bar = {dataset:{tip:text}, closest(){ return this; }, contains(){ return false; }};
  const elsewhere = {closest(){ return null; }};
  panel.dispatchEvent({type:'pointerover', target:bar});
  assert.equal(tip.hidden, false);
  assert.equal(tip.textContent, text, '提示内容用纯文本写入，数值在前');
  panel.dispatchEvent({type:'pointerout', target:bar, relatedTarget:{}, });
  assert.equal(tip.hidden, true, '离开条形收起');
  panel.dispatchEvent({type:'focusin', target:bar});
  assert.equal(tip.hidden, false, '键盘聚焦看到同一份提示');
  assert.equal(tip.textContent, text);
  // 用量面板的 scroll 监听在源码里先于系统/模板浮层注册，是 document 上的第 0 条
  const onScroll = b.documentListeners.scroll[0];
  onScroll();
  assert.equal(tip.hidden, false, 'Tab 到视野外的条形时浏览器会滚动，聚焦的提示不能因此消失');
  panel.dispatchEvent({type:'focusout', target:bar});
  assert.equal(tip.hidden, true);
  panel.dispatchEvent({type:'pointerout', target:bar, relatedTarget:{}, });
  panel.dispatchEvent({type:'pointerover', target:bar});
  onScroll();
  assert.equal(tip.hidden, false, '悬停提示在滚动后跟着条形重新定位：指针不动就不会再有悬停事件，不能收起');
  panel.dispatchEvent({type:'pointerout', target:bar, relatedTarget:{}, });
  assert.equal(tip.hidden, true, '滚动结束后浏览器补发 pointerout，指针已离开条形才收起');
  panel.dispatchEvent({type:'click', target:elsewhere});
  assert.equal(tip.hidden, true, '点别处收起（触屏点按后没有悬停）');
  panel.dispatchEvent({type:'click', target:bar});
  assert.equal(tip.hidden, false, '点条形显示');
  b.run('usageData = {...usageData, pending: 1}; paintUsage()');   // 数据变了才会重画（换新对象，不动共享的夹具）
  assert.equal(tip.hidden, true, '重画后旧节点已不在，提示框随之收起');
});

test('用量面板：离开后停掉 10 秒刷新，回来重新取数', async () => {
  const calls = [], timers = [];
  const b = boot(usageFetch(calls, usageFixture));
  b.context.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
  b.context.clearTimeout = id => { timers[id - 1] = null; };
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.equal(calls.length, 1);
  assert.deepEqual(timers.filter(Boolean).map(([, ms]) => ms), [10000], '取数完成后排一次 10 秒刷新');
  b.run('navigate({usage:false,project:null,session:null,new:false})');
  assert.equal(b.run('usageTimer'), 0, '离开面板即清掉定时器');
  assert.ok(timers.every(t => !t), '没有残留定时器');
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.equal(calls.length, 2, '回到面板重新取数');
  assert.match(b.node('main').innerHTML, /id="usagestate">统计完成/);
});

// 定时刷新的桩：记下排进去的回调，测试自己触发“10 秒到点”
function usageTicker(b){
  const timers = [];
  b.context.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
  b.context.clearTimeout = id => { timers[id - 1] = null; };
  return () => { const [fn, ms] = timers.find(Boolean); assert.equal(ms, 10000); fn(); };
}

test('用量面板：数据没变时定时刷新不重画', async () => {
  const calls = [];
  const b = boot(usageFetch(calls, usageFixture));
  const tick = usageTicker(b);
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  const markup = b.node('main').innerHTML, writes = b.node('main').htmlWrites;
  assert.match(markup, /<div id="usagebody"><div class="utiles">/, '指标、图例与三张表都在数据区里');
  tick(b);
  await flush();
  assert.equal(calls.length, 2, '10 秒到点重新取数');
  assert.equal(b.node('main').htmlWrites, writes, '数据没变：不重写 main，条形还是原来那些节点');
  assert.equal(b.node('main').innerHTML, markup);
  assert.equal(b.node('usagebody').htmlWrites, 0);
  assert.equal(b.node('usage').classList.contains('is-loading'), false, '取数结束后恢复不透明度');
});

test('用量面板：数据变了只换数据区', async () => {
  const calls = [];
  let data = usageFixture;
  const b = boot(async url => { calls.push(url); return url.startsWith('/usage') ? response(data) : response([]); });
  const tick = usageTicker(b);
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  const writes = b.node('main').htmlWrites, markup = b.node('main').innerHTML;
  const dropdown = b.node('usrange').onchange, tips = b.node('usage').listeners.pointerover.length;
  data = {...usageFixture, pending:2,
    projects:[{project:'/p/b',input:100,output:10,cache_read:30,cache_creation:30,messages:6}]};
  tick();
  await flush();
  assert.equal(calls.length, 2);
  assert.equal(b.node('main').htmlWrites, writes, '标题与范围下拉留在原处');
  assert.equal(b.node('usrange').onchange, dropdown, '下拉不重建、不重绑');
  assert.equal(b.node('usage').listeners.pointerover.length, tips, '面板不重建，提示框监听不重绑');
  assert.equal(b.node('usagebody').htmlWrites, 1, '只换数据区');
  assert.match(b.node('usagebody').innerHTML, /<div class="utiles">[\s\S]*<h3>按项目<\/h3>[\s\S]*<th scope="row">b<\/th>/);
  assert.equal(b.node('usagestate').textContent, '统计中：还有 2 个会话未补齐，数字会继续变化');
  assert.equal(b.node('main').innerHTML, markup, '整块 HTML 没有重写');
});

test('用量面板：重新进入时即使数据相同也整块画出', async () => {
  const calls = [];
  const b = boot(usageFetch(calls, usageFixture));
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  const first = b.node('main').innerHTML, writes = b.node('main').htmlWrites;
  b.run('navigate({usage:false,project:null,session:null,new:false})');   // 离开：main 换成项目列表
  assert.equal(b.run('usageMounted()'), false);
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.equal(calls.length, 2);
  assert.ok(b.node('main').htmlWrites >= writes + 2, '空壳与整块面板都重新画出来');
  assert.equal(b.node('main').innerHTML, first);
});

test('用量面板：重画后提示框锚到同一根条形', async () => {
  let data = usageFixture;
  const b = boot(async url => url.startsWith('/usage') ? response(data) : response([]));
  const tick = usageTicker(b);
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  const tip = b.node('viztip'), panel = b.node('usage');
  // 桩 DOM 没有真正的查询：按“数据区写过几次”给出重画前后各代的条形，第 4 代起只剩 1 根
  const generations = new Map();
  const barsFor = gen => {
    if(!generations.has(gen)) generations.set(gen, Array.from({length: gen >= 4 ? 1 : 2}, (_, i) => ({
      gen, i, dataset:{tip:`第 ${gen} 代第 ${i} 根`}, focusCount:0,
      closest(sel){ return sel === '.utable' ? table : this; },
      focus(){ this.focusCount++; b.context.document.activeElement = this; }})));
    return generations.get(gen);
  };
  const table = {querySelectorAll(){ return barsFor(1 + b.node('usagebody').htmlWrites); }};
  panel.querySelectorAll = sel => sel === '.utable' ? [table] : [];
  panel.dispatchEvent({type:'pointerover', target:barsFor(1)[1]});
  assert.equal(tip.hidden, false);
  assert.equal(tip.textContent, '第 1 代第 1 根');
  // 数据变了只换数据区：同一位置（第 0 张表第 1 根）换成新节点，提示框跟着锚过去
  data = {...usageFixture, pending:1};
  tick();
  await flush();
  assert.equal(b.node('usagebody').htmlWrites, 1);
  assert.equal(tip.hidden, false, '重画后提示框仍然显示');
  assert.equal(b.run('usageTipAnchor'), barsFor(2)[1], '锚到同一位置的新条形');
  assert.equal(tip.textContent, '第 2 代第 1 根');
  assert.equal(barsFor(2)[1].focusCount, 0, '原来只是悬停：不移焦点');
  // 键盘聚焦的条形：焦点跟着移到新条形上
  b.context.document.activeElement = barsFor(2)[1];
  data = {...usageFixture, pending:3};
  tick();
  await flush();
  assert.equal(b.run('usageTipAnchor'), barsFor(3)[1]);
  assert.equal(barsFor(3)[1].focusCount, 1, '原来有键盘焦点：焦点移过去');
  assert.equal(barsFor(3)[0].focusCount, 0);
  assert.equal(tip.textContent, '第 3 代第 1 根');
  // 那个位置没有条形了（行数变少）：保持收起，不乱锚
  b.context.document.activeElement = undefined;
  data = {...usageFixture, pending:4};
  tick();
  await flush();
  assert.equal(tip.hidden, true, '同一位置找不到条形就收起');
  assert.equal(b.run('usageTipAnchor'), null);
});

test('审批档位：下拉有五档；命令行改了模式时下拉跟着变', async () => {
  assert.match(html, /<option value="plan">只读规划<\/option>\s*<option value="acceptEdits">自动改文件<\/option>/);
  const b = boot();
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('view={project:"/p",session:"sid",new:false}');
  b.node('approvalsel').value = 'plan';
  b.run('onGlobalSse({data: JSON.stringify({type:"hosted_approval",seq:50,session:"sid",' +
    'data:{approval:"ask",previous:"plan",permission_mode:"default"}})})');
  assert.equal(b.node('approvalsel').value, 'ask');
  assert.match(b.node('sendst').textContent, /只读规划.*询问/, '状态行说明档位怎么变的');
  b.node('approvalsel').value = 'ask';
  b.run('onGlobalSse({data: JSON.stringify({type:"hosted_approval",seq:51,session:"other",' +
    'data:{approval:"full",previous:"ask",permission_mode:"default"}})})');
  assert.equal(b.node('approvalsel').value, 'ask', '别的会话的事件不动当前下拉');
  b.run('onGlobalSse({data: JSON.stringify({type:"hosted_approval",seq:52,session:"sid",' +
    'data:{approval:"dontAsk",previous:"ask",permission_mode:"dontAsk"}})})');
  assert.equal(b.node('approvalsel').value, 'ask', '不认识的档位不把下拉清空');
});

test('续跑：被中断的会话卡片有标记，会话头有横幅、续跑与忽略', async () => {
  const calls = [];
  const interrupted = {started_at:1730000000, prompt:'跑到一半的活', approval:'full', effort:null, model:'opus'};
  const b = boot(async (url, opts={}) => {
    calls.push([url, opts.method, opts.body && JSON.parse(opts.body)]);
    if(url === '/sessions') return response([{id:'sid',title:'半截活',project:'/p',cwd:'/p',state:'idle',tokens:{},interrupted}]);
    if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
    if(url.endsWith('/jobs')) return response({session:'sid',running:[],queued:[],recent:[]});
    if(url === '/sessions/sid') return response({id:'sid',cwd:'/p',state:'idle',tokens:{},tool_uses:{},subagents:[],tasks:[],interrupted});
    if(url === '/sessions/sid/resume') return {ok:true, status:202, json:async () => ({hosted_id:'h-1', job_id:'j-9'})};
    if(url === '/sessions/sid/dismiss-interrupted') return response({ok:true});
    return response({});
  });
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  // 沙箱去掉了启动时的 load()，navigate 自身不拉列表：先 load 再进项目列表
  b.run('load(); navigate({project:"/p",session:null,new:false})');
  await flush();
  assert.match(b.node('sessioncards').innerHTML, /chip interrupted[^>]*>被中断/);
  b.run('view={project:"/p",session:"sid",new:false}; renderConversation("sid",true)');
  await flush();
  const banner = b.node('interruptedbox').innerHTML;
  assert.match(banner, /没跑完/);
  assert.match(banner, /跑到一半的活/);
  assert.match(banner, /id="resumebtn"/);
  assert.match(banner, /id="dismissintbtn"/);
  b.node('resumebtn').click();
  await flush();
  assert.ok(calls.some(c => c[0] === '/sessions/sid/resume' && c[1] === 'POST'));
  assert.match(b.node('sendst').textContent, /已重新托管/);
  assert.equal(b.node('interruptedbox').innerHTML, '', '续跑后横幅消失');
  b.run(`renderInterrupted({id:"sid",interrupted:${JSON.stringify(interrupted)}})`);
  b.node('dismissintbtn').click();
  await flush();
  assert.ok(calls.some(c => c[0] === '/sessions/sid/dismiss-interrupted' && c[1] === 'POST'));
  assert.deepEqual(calls.filter(c=>c[1]==='POST').map(c=>c[2]), [{started_at:interrupted.started_at},{started_at:interrupted.started_at}]);
  assert.equal(b.node('interruptedbox').innerHTML, '');
  b.run('renderInterrupted({id:"sid",interrupted:null})');
  assert.equal(b.node('interruptedbox').innerHTML, '', '没有被打断的回合时不显示横幅');
  assert.match(html, /<div id="interruptedbox"><\/div>\s*<div id="interactions"><\/div>/);
});

test('续跑：请求进行中按钮禁用且跨重画保留，失败时横幅保留并写明原因', async () => {
  const interrupted = {started_at:1730000000, prompt:'跑到一半的活', approval:'full', effort:null, model:'opus'};
  let finishResume = null, dismissFails = true;
  const b = boot(async url => {
    if(url === '/sessions/sid/resume') return new Promise(resolve => { finishResume = resolve; });
    if(url === '/sessions/sid/dismiss-interrupted')
      return dismissFails ? {ok:false, status:500, json:async () => ({error:'会话目录已不存在'})} : response({ok:true});
    return response({});
  });
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; convState.id="sid"; convState.detail={id:"sid",interrupted:'
    + JSON.stringify(interrupted) + '}; renderInterrupted(convState.detail)');
  b.node('resumebtn').click();
  await flush();
  assert.equal(typeof finishResume, 'function', '续跑请求已发出且尚未返回');
  assert.equal(b.node('resumebtn').disabled, true);
  b.run('renderInterrupted(convState.detail)');   // 轮询在请求返回前重画横幅
  assert.match(b.node('interruptedbox').innerHTML, /id="resumebtn" disabled/, '重画后按钮仍禁用，不能再点一次');
  finishResume({ok:false, status:500, json:async () => ({error:'启动失败'})});
  await flush();
  assert.match(b.node('sendst').textContent, /续跑失败: 启动失败/, '失败原因写进状态行');
  const failed = b.node('interruptedbox').innerHTML;
  assert.match(failed, /跑到一半的活/, '续跑失败时横幅保留');
  assert.match(failed, /class="terror">续跑失败: 启动失败</, '原因同时写进横幅：状态行的瞬时提示只停留 10 秒');
  assert.doesNotMatch(failed, / disabled/, '失败后按钮恢复可点');
  b.node('dismissintbtn').click();
  await flush();
  assert.match(b.node('interruptedbox').innerHTML, /忽略失败: 会话目录已不存在</);
  dismissFails = false;
  b.node('dismissintbtn').click();
  await flush();
  assert.equal(b.node('interruptedbox').innerHTML, '', '忽略成功后横幅消失');
  assert.equal(b.run('interruptedBusy.size + interruptedErrors.size'), 0, '不残留进行中标记与旧错误');
});

test('状态行：瞬时提示显示期间例行刷新不覆盖；发送状态优先；到期后回落任务状态', async () => {
  const b = boot();
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('curPanel={type:"conv",key:"sid"}; convState.id="sid"; convState.detail={id:"sid",state:"idle"}');
  b.run('flashSendSt("sid", "已重新托管并发送续跑提示")');
  b.run('updateSendSt("sid")');
  assert.equal(b.node('sendst').textContent, '已重新托管并发送续跑提示', '例行刷新不冲掉瞬时提示');
  b.run('convState.detail={id:"sid",state:"working",activity:{kind:"tool",tool:"Bash",label:"执行 Bash",since:1}}; updateSendSt("sid")');
  assert.equal(b.node('sendst').textContent, '已重新托管并发送续跑提示', '回合开始后的任务活动文案也不冲掉它');
  b.run('sendJobs.sid={status:"sending",text:"hi"}; updateSendSt("sid")');
  assert.equal(b.node('sendst').textContent, '发送中…', '发送状态优先于瞬时提示');
  // 真实计时器：提示到期后回落任务状态
  const real = boot();
  real.run('curPanel={type:"conv",key:"sid"}; convState.id="sid"; convState.detail={id:"sid",state:"idle"}');
  real.run('flashSendSt("sid", "审批模式已更新", 15)');
  assert.equal(real.node('sendst').textContent, '审批模式已更新');
  await new Promise(resolve => setTimeout(resolve, 40));
  real.run('updateSendSt("sid")');
  assert.equal(real.node('sendst').textContent, '', '到期后回落任务状态');
});

// bindSendBox 里十处失败提示的桩：控件、请求地址、非 2xx 时的文案前缀、请求抛错时的文案前缀
const sendFailures = [
  ['unhostbtn', '/hosted/h1', '退出托管失败: ', '退出托管错误: '],
  ['intbtn', '/sessions/a/interrupt', '中断失败: ', '中断错误: '],
  ['approvalsel', '/sessions/a/approval', '失败: ', '审批模式保存失败: '],
  ['effortsel', '/sessions/a/effort', '思考档位失败: ', '思考档位保存失败: '],
  ['fastcb', '/sessions/a/fast', 'fast 切换失败: ', 'fast 切换失败: '],
];
// 触发一个控件的失败路径（http：非 2xx；throw：请求本身抛错），返回停在“失败提示刚写下”的页面
async function failingComposer(control, url, mode){
  const b = boot(async address => {
    if(address === url){
      if(mode === 'throw') throw Error('offline');
      return {ok:false, status:500, json:async () => ({error:'会话正忙'})};
    }
    return frontendFetch(address);
  });
  b.context.setTimeout = () => 0;      // 提示回落的定时器与请求超时都不真的排
  b.context.clearTimeout = () => {};
  // 失败处理会调 load() 重新渲染：桩里 renderMain 只把面板标记恢复成当前会话
  b.run('renderMain=()=>{curPanel={type:"conv",key:"a"}}; view={project:"/p",session:"a"};' +
    'curPanel={type:"conv",key:"a"}; convState.id="a";');
  // 回合进行中：例行刷新写的是任务活动文案，不是空串
  b.run('convState.detail={id:"a",state:"working",activity:{kind:"tool",tool:"Bash",label:"执行 Bash",since:1}}');
  b.run('bindSendBox("a", {hosted:true, hosted_id:"h1"})');
  const el = b.node(control);
  if(control === 'unhostbtn' || control === 'intbtn') el.click();
  else if(control === 'fastcb'){ el.checked = true; el.dispatchEvent({type:'change'}); }
  else { el.value = control === 'approvalsel' ? 'ask' : 'high'; el.dispatchEvent({type:'change'}); }
  await flush();
  return b;
}

test('状态行：中断失败的原因不被每秒刷新冲掉', async () => {
  for(const [control, url, failText, errText] of sendFailures) for(const mode of ['http', 'throw']){
    const b = await failingComposer(control, url, mode);
    const text = b.node('sendst').textContent;
    if(mode === 'http') assert.equal(text, failText + '会话正忙');
    else assert.ok(text.startsWith(errText) && text.includes('offline'), `${control} 请求抛错：${text}`);
    for(let i = 0; i < 3; i++){ b.run('updateSendSt("a")'); await flush(); }
    assert.equal(b.node('sendst').textContent, text, `${control} ${mode}：每秒刷新不冲掉失败原因`);
    assert.equal(b.run('sendStFlash.id'), 'a', '失败提示登记为该面板的瞬时提示');
    assert.ok(b.run('sendStFlash.until - Date.now()') > 7000, '失败原因停留约 8 秒');
  }
});

test('状态行：失败提示到期后回落任务状态', async () => {
  const b = await failingComposer('intbtn', '/sessions/a/interrupt', 'http');
  assert.equal(b.node('sendst').textContent, '中断失败: 会话正忙');
  b.run('sendStFlash.until = Date.now() - 1');   // 8 秒过去
  b.run('updateSendSt("a")');
  assert.match(b.node('sendst').textContent, /^执行 Bash/, '到期后回落为任务状态');
});

test('状态行：面板重画后瞬时提示补回', async () => {
  const b = await failingComposer('unhostbtn', '/hosted/h1', 'http');
  assert.equal(b.node('sendst').textContent, '退出托管失败: 会话正忙');
  // 输入区整体重画（退出托管后置空面板重新渲染）：状态行是一个全新的空节点
  const fresh = b.node('sendst-fresh');
  const getElementById = b.context.document.getElementById;
  b.context.document.getElementById = id => id === 'sendst' ? fresh : getElementById(id);
  b.run('updateSendSt("a")');
  assert.equal(fresh.textContent, '退出托管失败: 会话正忙', '例行刷新把还在显示的提示补回新节点');
  // 发送状态与图片错误照常优先
  b.run('sendJobs.a={status:"sending",text:"hi"}; updateSendSt("a")');
  assert.equal(fresh.textContent, '发送中…');
  b.run('delete sendJobs.a; imageDraft("a").error="图片读取失败"; updateSendSt("a")');
  assert.equal(fresh.textContent, '图片读取失败');
  b.run('imageDraft("a").error=""; updateSendSt("a")');
  assert.equal(fresh.textContent, '退出托管失败: 会话正忙', '更高优先级的状态撤走后提示仍在，补回来');
  // 提示属于别的面板：不补回
  b.run('sendStFlash.id="other"');
  fresh.textContent = '';
  b.run('updateSendSt("a")');
  assert.match(fresh.textContent, /^执行 Bash/, '别的面板的提示不往本面板补');
});

test('实时输出：附着到流式预览卡，累计末尾只前进，结束后保留到对账', () => {
  const b = boot();
  b.run(`applyStreamPart({id:"toolu_1",kind:"tool",phase:"done",name:"Bash",tool_use_id:"toolu_1",input:{command:"ls"},input_ok:true,job:"j1"})`);
  b.run(`applyToolOutput({hosted:"h1",job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",text:"line 1\\n",bytes:7,lines:1,done:false,status:""})`);
  let out = b.run('liveParts.get("toolu_1").output');
  assert.equal(out.text, 'line 1\n');
  assert.equal(out.done, false);
  assert.equal(out.lines, 1);
  // 更短的迟到事件不能把累计末尾回退
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"li",bytes:2,lines:0,done:false})`);
  assert.equal(b.run('liveParts.get("toolu_1").output.text'), 'line 1\n');
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"line 1\\nline 2\\n",bytes:14,lines:2,done:false})`);
  // 卡片文案与输出块
  b.run(`var sum={innerHTML:""}, body={className:"",textContent:"",scrollHeight:0,clientHeight:0,scrollTop:0};
    Object.assign(liveParts.get("toolu_1"), {summaryEl:sum, bodyEl:body});
    updateLivePartNode(liveParts.get("toolu_1"))`);
  assert.match(b.run('sum.innerHTML'), /Bash[\s\S]*ls[\s\S]*运行中[\s\S]*2 行/);
  assert.equal(b.run('body.className'), 'tool-out liveout');
  assert.equal(b.run('body.textContent'), 'line 1\nline 2\n');
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"line 1\\nline 2\\n",bytes:14,lines:2,done:true,status:"completed"})`);
  b.run('updateLivePartNode(liveParts.get("toolu_1"))');
  assert.match(b.run('sum.innerHTML'), /已结束/);
  assert.doesNotMatch(b.run('sum.innerHTML'), /运行中/);
  // 结束之后同任务的迟到事件不回退
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"line 1\\n",bytes:7,lines:1,done:false})`);
  assert.equal(b.run('liveParts.get("toolu_1").output.done'), true);
  assert.equal(b.run('liveParts.get("toolu_1").output.text'), 'line 1\nline 2\n');
  // 正式工具卡落盘后对账移除
  b.run('convState.msgs=[{role:"assistant",parts:[{type:"tool",tool_use_id:"toolu_1",name:"Bash"}]}]');
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("toolu_1")'), false);
  assert.equal(b.run('liveOutputs.has("toolu_1")'), false);
});

test('实时输出：没有预览卡时自建卡，快照与详情兜底，结束的 job 屏蔽迟到事件', () => {
  assert.match(html, /"tool_output"/);
  const b = boot();
  // 中途打开页面：只有详情里的 live_outputs，没有 stream_part
  b.run(`applyLiveOutputs([{hosted:"h1",job:"j1",tool_use_id:"toolu_9",task_id:"t-9",name:"PowerShell",input:{command:"ping x"},text:"a\\nb\\n",bytes:4,lines:2,done:false,status:""}])`);
  const made = b.run('liveParts.get("out:toolu_9")');
  assert.equal(made.kind, 'tool');
  assert.equal(made.name, 'PowerShell');
  assert.equal(made.done, true);
  assert.equal(made.input.command, 'ping x');
  assert.equal(made.output.text, 'a\nb\n');
  // 事件到达后并到同一张卡上
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_9",task_id:"t-9",text:"a\\nb\\nc\\n",bytes:6,lines:3,done:false})`);
  assert.equal(b.run('liveParts.get("out:toolu_9").output.text'), 'a\nb\nc\n');
  assert.equal(b.run('liveParts.size'), 1);
  // 详情里已经没有它（旧的列表）：本地条目不删
  b.run('applyLiveOutputs([])');
  assert.equal(b.run('liveParts.has("out:toolu_9")'), true);
  // 同一条工具调用换了一个任务：文本从头开始
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_9",task_id:"t-10",text:"new\\n",bytes:4,lines:1,done:false})`);
  assert.equal(b.run('liveParts.get("out:toolu_9").output.text'), 'new\n');
  // 结束的 job 屏蔽迟到事件
  b.run('markJobEnded("j2")');
  b.run(`applyToolOutput({job:"j2",tool_use_id:"toolu_late",task_id:"t-l",text:"x"})`);
  assert.equal(b.run('liveParts.has("out:toolu_late")'), false);
  b.run('clearLiveStream()');
  assert.equal(b.run('liveOutputs.size'), 0);
});

test('实时输出：代次变化时标题与参数跟着换任务', () => {
  const b=boot();
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_g",task_id:"t-a",generation:1,revision:1,
    name:"Bash",input:{command:"old"},text:"x\\n",bytes:2,lines:1,done:false})`);
  assert.equal(b.run('liveOutputs.get("toolu_g").name'),'Bash');
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_g",task_id:"t-b",generation:2,revision:1,
    name:"PowerShell",input:{command:"new"},text:"",bytes:0,lines:0,done:false})`);
  const out=b.run('liveOutputs.get("toolu_g")');
  assert.equal(out.task_id,'t-b');
  assert.equal(out.name,'PowerShell');
  assert.equal(out.input.command,'new');
  assert.equal(out.text,'');
  assert.equal(b.run('liveToolBlock("toolu_g").name'),'PowerShell');
  assert.equal(b.run('liveToolBlock("toolu_g").input.command'),'new');
  // 旧代次的迟到帧不能把标题/参数换回去
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_g",task_id:"t-a",generation:1,revision:9,
    name:"Bash",input:{command:"old"},text:"old",bytes:99,lines:5,done:false})`);
  assert.equal(b.run('liveOutputs.get("toolu_g").input.command'),'new');
  assert.equal(b.run('liveOutputs.get("toolu_g").name'),'PowerShell');
});
test('实时输出：贴底时自动跟底，往上翻看时不打扰', () => {
  const b = boot();
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",text:"1\\n",lines:1,done:false})`);
  b.run(`var body={className:"",textContent:"",scrollHeight:300,clientHeight:100,scrollTop:0};
    Object.assign(liveParts.get("out:toolu_1"), {summaryEl:{innerHTML:""}, bodyEl:body})`);
  b.run('body.scrollTop = 200');             // 贴底（body 是沙箱全局）
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"1\\n2\\n",lines:2,done:false});
    updateLivePartNode(liveParts.get("out:toolu_1"))`);
  assert.equal(b.run('body.scrollTop'), 300);
  b.run('body.scrollTop = 20');              // 往上翻看
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"1\\n2\\n3\\n",lines:3,done:false});
    updateLivePartNode(liveParts.get("out:toolu_1"))`);
  assert.equal(b.run('body.scrollTop'), 20);
});

test('实时输出：事件与快照只进当前会话，命令还在跑时对账不移除，裁到上限后按字节数更新', () => {
  const b = boot();
  b.run('view={project:"/p",session:"s1",new:false}');
  // 其他会话的命令输出不进当前对话
  b.run(`handleSseMessage({type:"tool_output",session:"s2",seq:1,
    data:{job:"j1",tool_use_id:"toolu_other",task_id:"t-o",text:"x"}})`);
  assert.equal(b.run('liveParts.has("out:toolu_other")'), false);
  // 会话级快照顶层的 live_outputs：重连后没有 stream_part 也能显示
  b.run(`handleSseMessage({type:"snapshot",seq:1,session:"s1",data:{starred_projects:[],live_outputs:[
    {hosted:"h1",job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",input:{command:"ls"},text:"a\\n",bytes:2,lines:1,done:false,status:""}]}})`);
  assert.equal(b.run('liveParts.get("out:toolu_1").output.text'), 'a\n');
  // 详情轮询兜底：并到同一张卡
  b.run(`applySessionDetail({id:"s1",cwd:"/p",state:"working",tokens:{},tool_uses:{},subagents:[],tasks:[],
    live_outputs:[{job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",text:"a\\nb\\n",bytes:4,lines:2,done:false,status:""}]})`);
  assert.equal(b.run('liveParts.get("out:toolu_1").output.text'), 'a\nb\n');
  assert.equal(b.run('liveParts.size'), 1);
  // 正式工具卡在命令执行期间就已落盘（结果未出）：命令还在跑时输出卡保留，结束后才对账移除
  b.run('convState.msgs=[{role:"assistant",parts:[{type:"tool",tool_use_id:"toolu_1",name:"Bash"}]}]');
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("out:toolu_1")'), true);
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"a\\nb\\n",bytes:4,lines:2,done:true,status:"completed"})`);
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("out:toolu_1")'), false);
  assert.equal(b.run('liveOutputs.has("toolu_1")'), false);
  // 末尾裁到上限后长度不再增长：同长度的新帧按已读字节数识别，字节数更小的旧帧不回退
  const tail = "x".repeat(50), slid = tail.slice(1) + "y";
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_2",task_id:"t-2",name:"Bash",text:${JSON.stringify(tail)},bytes:100,lines:5,done:false})`);
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_2",task_id:"t-2",text:${JSON.stringify(slid)},bytes:120,lines:6,done:false})`);
  assert.equal(b.run('liveParts.get("out:toolu_2").output.text'), slid);
  assert.equal(b.run('liveParts.get("out:toolu_2").output.lines'), 6);
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_2",task_id:"t-2",text:${JSON.stringify(tail)},bytes:100,lines:5,done:false})`);
  assert.equal(b.run('liveParts.get("out:toolu_2").output.text'), slid);
  assert.equal(b.run('liveParts.get("out:toolu_2").output.lines'), 6);
});

test('实时输出：错过结束事件时，连续两份更新的列表里没有它就标为已结束', () => {
  const b = boot();
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",text:"a\\n",lines:1,done:false})`);
  const t = b.run('liveOutputs.get("toolu_1").updatedAt');
  b.run(`applyLiveOutputs([], ${t - 1000})`);          // 列表比本地条目旧：不算缺席
  assert.equal(b.run('liveOutputs.get("toolu_1").misses'), 0);
  b.run(`applyLiveOutputs([], ${t + 5000})`);          // 第一份更新的空列表
  assert.equal(b.run('liveOutputs.get("toolu_1").done'), false);
  b.run(`applyLiveOutputs([])`);                       // 不知道多新的列表只增不删
  assert.equal(b.run('liveOutputs.get("toolu_1").misses'), 1);
  b.run(`applyLiveOutputs([], ${t + 6000})`);          // 第二份
  assert.equal(b.run('liveOutputs.get("toolu_1").done'), true);
  b.run(`var sum={innerHTML:""}, body={className:"",textContent:"",scrollHeight:0,clientHeight:0,scrollTop:0};
    Object.assign(liveParts.get("out:toolu_1"), {summaryEl:sum, bodyEl:body}); updateLivePartNode(liveParts.get("out:toolu_1"))`);
  assert.match(b.run('sum.innerHTML'), /已结束/);
  // 列表里还有它：缺席计数清零
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_2",task_id:"t-2",text:"b\\n",done:false})`);
  const t2 = b.run('liveOutputs.get("toolu_2").updatedAt');
  b.run(`applyLiveOutputs([], ${t2 + 5000})`);
  b.run(`applyLiveOutputs([{job:"j1",tool_use_id:"toolu_2",task_id:"t-2",text:"b\\n",done:false}], ${t2 + 6000})`);
  assert.equal(b.run('liveOutputs.get("toolu_2").misses'), 0);
  assert.equal(b.run('liveOutputs.get("toolu_2").done'), false);
  b.run(`applyLiveOutputs([]); applyLiveOutputs([]); applyLiveOutputs([])`);
  assert.equal(b.run('liveOutputs.get("toolu_2").done'), false);
});

test('增量刷新：有新消息时连同前面一小段一起重取，已加载的工具消息补上结果', async () => {
  for(const tailFails of [false, true]){
    // 服务端的当前消息表：工具结果是在工具调用落盘之后才合并进同一条消息的
    const server = {messages: [
      {role:'user', ts:1, parts:[{type:'text', text:'跑个长命令'}]},
      {role:'assistant', ts:2, parts:[{type:'tool', name:'Bash', tool_use_id:'t1', input_data:{command:'sleep 9'}}]},
    ]};
    let tailRequests = 0;
    // 深拷贝：服务端的消息与页面里的不共用引用，页面只能靠自己重取拿到结果
    const page = data => response(JSON.parse(JSON.stringify(data)));
    const b = boot(async url => {
      if(url === '/sessions/a/messages?limit=100')
        return page({size:20, total:2, end:2, start:0, messages:server.messages});
      if(url === '/sessions/a/messages?from=2&limit=500&reconcile=t1'){
        // 命令跑完：结果合并进那条工具消息，随后模型给出最终回复
        server.messages[1].parts[0].result = {kind:'text', text:'ok'};
        server.messages.push({role:'assistant', ts:3, parts:[{type:'text', text:'DONE'}]});
        return page({size:30, total:3, end:3, start:2, messages:[server.messages[2]]});
      }
      if(url === '/sessions/a/messages?from=0&limit=500'){
        tailRequests += 1;
        return tailFails ? {ok:false, status:500, json:async () => ({error:'boom'})}
          : page({size:30, total:3, end:3, start:0, messages:server.messages});
      }
      return frontendFetch(url);
    });
    b.run('renderMain=()=>{}; view={project:"/p",session:"a"}');
    await b.run('renderConversation("a",true)');
    assert.equal(b.run('convState.msgs[1].parts[0].result || null'), null, '首次加载时命令还在跑');
    await b.run('renderConversation("a",false)');
    assert.equal(b.run('convState.msgs.length'), 3);
    assert.equal(b.run('convState.cursor'), 3);
    assert.equal(b.run('convState.msgs[2].parts[0].text'), 'DONE');
    assert.equal(tailRequests, 1);
    if(tailFails){
      // 重取失败：退回原来的只追加，不丢新消息
      assert.equal(b.run('convState.msgs[1].parts[0].result || null'), null);
      assert.match(b.node('conv').innerHTML, /待结果/);
    }else{
      assert.equal(b.run('convState.msgs[1].parts[0].result.text'), 'ok');
      assert.match(b.node('conv').innerHTML, /完成/);
      assert.doesNotMatch(b.node('conv').innerHTML, /待结果/);
    }
  }
  // 没有新消息时不发重取请求：日常轮询的流量不变
  const fromRequests = [];
  const quiet = boot(async url => {
    if(url.includes('/messages?from=')) fromRequests.push(url);
    return frontendFetch(url);
  });
  quiet.run('renderMain=()=>{}; view={project:"/p",session:"a"}');
  await quiet.run('renderConversation("a",true)');
  await quiet.run('renderConversation("a",false)');
  assert.equal(quiet.run('convState.msgs.length'), 0);
  assert.deepEqual(fromRequests, ['/sessions/a/messages?from=0&limit=500'], '只有一次增量请求，没有重取');
});

// 增量刷新的桩：首屏、增量、重取三段请求由 reply 应答（返回 falsy 时走 frontendFetch），
// 应答一律深拷贝——页面与服务端不共用引用，页面只能靠自己重取拿到合并后的结果
const say = (role, text, ts) => ({role, ts, parts:[{type:'text', text}]});
const pageOf = data => response(JSON.parse(JSON.stringify(data)));
const convTexts = b => b.run('convState.msgs.map(m => m.parts[0].text || m.parts[0].tool_use_id)');
function convBoot(reply){
  const b = boot(async url => reply(url) || frontendFetch(url));
  b.run('renderMain=()=>{}; view={project:"/p",session:"a"}');
  return b;
}

test('上下文：回复事件立即更新，迟到的详情和另一条事件流不能覆盖压缩后的值', async () => {
  let delay = false, finish;
  const b = convBoot(url => {
    if(url !== '/sessions/a') return;
    const old = response({...detailData('a'), context_tokens:12000});
    return delay ? new Promise(resolve => { finish = () => resolve(old); }) : old;
  });
  b.run('scheduleListRefresh=()=>{}; scheduleConvRefresh=()=>{}');
  await b.run('renderConversation("a",true)');
  delay = true;
  const pending = b.run('renderConversation("a",false)');
  const emit = (type, seq, ctx, stream='onSessionSse', session='a') => {
    const data = JSON.stringify({type,seq,session,data:{context_tokens:ctx}});
    b.run(`${stream}({data:${JSON.stringify(data)}})`);
  };
  emit('assistant_message', 5, 1001200);
  const chip = b.node('tokchip');
  const first = chip.textContent;
  assert.notEqual(first, '上下文 12.0k');
  emit('turn_finished', 6, 1002543);
  assert.notEqual(chip.textContent, first, '百万以上也能看出本轮增长');
  assert.match(chip.title, /1002543/);
  assert.match(b.node('overviewwrap').innerHTML, /1002543/);
  emit('turn_finished', 7, 4300);
  emit('assistant_message', 5, 1001200, 'onGlobalSse');
  emit('turn_finished', 8, 5555, 'onSessionSse', 'b');
  finish(); await pending;
  assert.equal(chip.textContent, '上下文 4.3k');
  assert.equal(b.run('convState.detail.context_tokens'), 4300);
  assert.match(b.node('overviewwrap').innerHTML, /4\.3k/);
});

test('上下文：压缩成功后没有新回复也立即降到压缩后的大小', async () => {
  const b = convBoot(url => url === '/sessions/a' && response({...detailData('a'), context_tokens:420528}));
  b.run('scheduleListRefresh=()=>{}; scheduleConvRefresh=()=>{}');
  await b.run('renderConversation("a",true)');
  assert.match(b.node('tokchip').textContent, /420\.5k/);
  const emit = (type, seq, ctx, stream='onSessionSse') => b.run(
    `${stream}({data:${JSON.stringify(JSON.stringify({type, seq, session:'a', data:{at:1, context_tokens:ctx}}))}})`);
  emit('context_compacted', 5, 15510);
  assert.match(b.node('tokchip').textContent, /15\.5k/, '会话流直推');
  assert.equal(b.run('convState.detail.context_tokens'), 15510);
  assert.match(b.node('overviewwrap').innerHTML, /15\.5k/);
  emit('context_compacted', 6, 15510, 'onGlobalSse');
  assert.match(b.node('tokchip').textContent, /15\.5k/);
  emit('assistant_message', 7, 42430);
  assert.match(b.node('tokchip').textContent, /42\.4k/, '下一条回复的实际用量照常覆盖');
});

test('修复：切换会话撤销旧定时器，旧面板点击和异步入口不能打断 B 加载', async () => {
  const timers = new Map(), posts = [];
  let finish;
  const b = boot(async (url, opts={}) => {
    if(opts.method) posts.push(url);
    if(url === '/sessions/b') return new Promise(r => { finish = r; });
    return frontendFetch(url);
  });
  b.context.setTimeout = (fn, ms) => { timers.set(fn,ms); return fn; };
  b.context.clearTimeout = fn => timers.delete(fn);
  b.run('navigate({project:"/p",session:"a"})'); await flush();
  typeDraft(b, '勿发送');
  const old = ['sendbtn','intbtn','unhostbtn','approvalsel','effortsel','fastcb'].map(id=>b.node(id).onclick || b.node(id).onchange);
  b.run('scheduleConvRefresh("a")');
  const timer = b.run('convTimer');
  b.run('navigate({project:"/p",session:"b"})');
  const request = b.run('convRequestGeneration');
  assert.equal(timers.has(timer), false);
  timer();
  for(const click of old) await click();
  await b.run('renderConversation("a",true)');
  assert.equal(b.run('convRequestGeneration'),request);
  assert.deepEqual(posts, []);
  finish(response(detailData('b'))); await flush();
  assert.equal(b.run('convState.id'), 'b');
  assert.equal(b.run('messageDrafts.get("a").text'), '勿发送');
});

test('修复：审批按 SID 排队，等待最后确认，失败阻止恢复并还原最后确认值', async () => {
  for(const fail of [false,true]){
    const calls = [], saves = [];
    const b = boot(async (url, opts={}) => {
      if(opts.method) calls.push([url,JSON.parse(opts.body)]);
      if(url.endsWith('/approval')) return new Promise(r=>saves.push(r));
      return {ok:false,status:500,json:async()=>({error:'停止'})};
    });
    b.context.setTimeout = ()=>0;
    b.run('view={session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{approval:"full"})');
    b.node('hostcb').checked = true;
    const sel = b.node('approvalsel');
    sel.value='ask'; sel.onchange(); sel.value='plan'; sel.onchange();
    typeDraft(b, '继续');
    const sending = b.node('sendbtn').onclick(); await flush();
    assert.equal(calls.length,1);
    b.run('updateHostedControls({id:"a",approval:"full"})');
    assert.equal(sel.value,'plan');
    saves.shift()(response({approval:'ask'})); await flush();
    assert.deepEqual(calls.map(x=>x[1].approval), ['ask','plan']);
    saves.shift()(fail ? {ok:false,status:409,json:async()=>({error:'保存失败'})} : response({approval:'plan'}));
    await sending;
    assert.equal(sel.value,fail?'ask':'plan');
    assert.equal(calls.length,fail?2:3);
    if(!fail) assert.deepEqual(calls[2],['/hosted',{resume_id:'a',profile:null,model:null,text:'继续',force:true,approval:'plan'}]);
    else assert.match(b.node('sendst').textContent,/保存失败/);
    assert.equal(b.node('msgbox').value,'继续');
    b.run('updateHostedControls({id:"a",approval:"full"},0)');
    assert.equal(sel.value,fail?'ask':'plan','早于保存发出的详情不回退档位');
  }
});

test('修复：详情软切换托管身份，发送限定目标，退出只作用于新进程，损坏审批不恢复', async () => {
  const calls=[];
  const b=boot(async (url,opts={})=>{
    if(!opts.method) return frontendFetch(url);
    calls.push([url,opts.body && JSON.parse(opts.body)]);
    return {ok:false,status:500,json:async()=>({error:'停止'})};
  });
  b.context.setTimeout=()=>0;
  b.run('renderMain=()=>{}; view={session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{hosted:true,hosted_id:"h1"})');
  typeDraft(b,'继续');
  b.run('applySessionDetail({id:"a",hosted:true,hosted_id:"h2",approval:"ask"})');
  assert.equal(b.node('hostcb').disabled,true);
  assert.equal(b.node('unhostbtn').hidden,false);
  assert.match(b.node('hostchips').innerHTML,/托管中/);
  await b.node('sendbtn').onclick();
  assert.equal(calls[0][1].expected_hosted_id,'h2');
  await b.node('unhostbtn').onclick();
  assert.equal(calls[1][0],'/hosted/h2');
  b.run('applySessionDetail({id:"a",hosted:false,approval_error:"损坏"})');
  assert.equal(b.node('unhostbtn').hidden,true);
  assert.equal(b.node('hostcb').disabled,false);
  assert.match(b.node('approvalerr').textContent,/损坏/);
  await b.node('sendbtn').onclick();
  assert.equal(calls.length,2);
  b.node('hostcb').checked=false;
  await b.node('sendbtn').onclick();
  assert.equal(calls[2][1].expected_hosted_id,null);
});

test('修复：恢复托管后详情尚未刷新，立即追发仍用已确认的进程', async () => {
  const posts=[];
  const b=boot(async (url,opts={})=>{
    if(opts.method) posts.push([url,JSON.parse(opts.body)]);
    if(url==='/hosted') return {status:202,json:async()=>({hosted_id:'new',job_id:'j'})};
    if(url==='/jobs/j') return response({status:'done'});
    if(url.endsWith('/message')) return {status:500,json:async()=>({error:'停止'})};
    return frontendFetch(url);
  });
  b.context.setTimeout=fn=>{fn();return 1;};
  b.run('renderMain=()=>{}; view={session:"a"}; curPanel={type:"conv",key:"a"}; bindSendBox("a",{approval:"ask"})');
  b.node('hostcb').checked=true;
  typeDraft(b,'恢复'); await b.node('sendbtn').onclick();
  typeDraft(b,'追发'); await b.node('sendbtn').onclick();
  assert.equal(posts[0][1].approval,'ask');
  assert.equal(posts[1][0],'/sessions/a/message');
  assert.equal(posts[1][1].expected_hosted_id,'new');
});

test('修复：409 只对账不换执行方式重发，新建 job 已有 SID 就不取托管列表', async () => {
  const calls=[];
  const b=boot(async (url,opts={})=>{
    calls.push([url,opts.method]);
    if(url==='/sessions/a/message') return {ok:false,status:409,json:async()=>({error:'进程已变更'})};
    if(url==='/hosted' && opts.method==='POST') return {status:202,json:async()=>({job_id:'j',hosted_id:'h'})};
    if(url==='/jobs/j') return response({status:'done',session:'created'});
    return frontendFetch(url);
  });
  b.context.setTimeout=fn=>{fn();return 1;};
  b.run('sessions=[{id:"a",project:"/p"}]; navigate({project:"/p",session:"a"})'); await flush();
  typeDraft(b,'继续'); calls.length=0;
  await b.node('sendbtn').onclick(); await flush();
  assert.equal(calls.filter(([,method])=>method==='POST').length,1);
  assert.ok(calls.some(([url])=>url==='/sessions/a'));
  assert.equal(b.node('msgbox').value,'继续');
  b.run('navigate({project:"/p",new:true})');
  typeDraft(b,'新建'); b.node('hostcb').checked=true;
  await b.node('sendbtn').onclick(); await flush();
  assert.equal(b.run('view.session'),'created');
  assert.equal(calls.some(([url,method])=>url.startsWith('/hosted') && method!=='POST'),false);
});

test('修复：SSE 重建接受低序号，旧连接的迟到帧与错误无效', () => {
  const sources=[];
  class Source {
    constructor(){ this.events={}; sources.push(this); }
    addEventListener(type,fn){ this.events[type]=fn; }
    close(){}
    send(seq,text){this.events.turn_delta({data:JSON.stringify({type:'turn_delta',seq,session:'a',data:{text}})});}
  }
  const b=boot(undefined,{EventSource:Source});
  b.context.setTimeout=()=>0;
  b.run('view={session:"a"}; connectSessionSse("a")');
  for(const [i,connect] of [[0,'connectGlobalSse()'],[1,'connectSessionSse("a")']]){
    const old=sources[i]; old.send(900,'旧');
    b.run(connect);
    const fresh=sources.at(-1); fresh.onopen(); fresh.send(1,'重建');
    old.onopen(); old.onerror(); old.send(901,'迟到');
    assert.equal(b.run('liveText'),'重建');
    assert.equal(b.run('sseDown.session || sseDown.global'),false);
    fresh.send(2,'继续'); assert.equal(b.run('liveText'),'继续');
  }
});

test('修复：上一轮终态迟到不清除新 job 的文本、工具和思考', () => {
  const b=boot(); b.context.setTimeout=()=>0;
  b.run(`view={session:"a"}; updateLiveBubble("新内容","B");
    applyStreamPart({id:"old",phase:"start",job:"A"});
    applyStreamPart({id:"new",phase:"start",job:"B"});
    applyToolOutput({tool_use_id:"t",job:"B",text:"hello",bytes:5});
    handleSseMessage({session:"a",type:"hosted_turn_done",data:{job:"A"}});
    handleSseMessage({session:"a",type:"turn_delta",data:{job:"A",text:"迟到"}})`);
  assert.equal(b.run('liveText'),'新内容');
  assert.equal(b.run('liveParts.has("old")'),false);
  assert.equal(b.run('liveParts.has("new") && liveOutputs.has("t")'),true);
  b.run('handleSseMessage({session:"a",type:"hosted_turn_done",data:{job:"B"}})');
  assert.equal(b.run('liveText.length + liveParts.size + liveOutputs.size'),0);
});

test('打码：原始命令仍发送，但接受、失败和转录对账不用原文', async () => {
  const raw = '/ghp_SYNTHETIC_TEST_SECRET command';
  const calls=[]; let observed;
  const b=boot(async (url, opts) => {
    if(url==='/sessions/sid/message'){
      calls.push(JSON.parse(opts.body));
      return {ok:true,status:202,json:async()=>({job_id:'j'})};
    }
    if(url==='/jobs/j'){
      observed={html:b.node('conv').innerHTML, state:b.node('sendst').textContent,
        job:b.run('JSON.stringify(sendJobs.sid)'), echo:b.run('JSON.stringify(pendingEcho.sid)')};
      return response({status:'failed',error:raw,result:raw});
    }
    return response([]);
  });
  b.context.setTimeout=fn=>{fn();return 1;};
  b.run('load=()=>{}; view={session:"sid"}; curPanel={type:"conv",key:"sid"}; convState.id="sid"; bindSendBox("sid", {})');
  b.node('msgbox').value=raw;
  await b.node('sendbtn').onclick();
  assert.equal(calls[0].text,raw);
  for(const text of Object.values(observed)) assert.doesNotMatch(text,/SYNTHETIC_TEST_SECRET/);
  assert.match(observed.html,/排队中/);
  assert.doesNotMatch(b.node('conv').innerHTML+b.node('sendst').textContent,/SYNTHETIC_TEST_SECRET/);
  assert.match(b.node('conv').innerHTML,/发送失败/);
  assert.equal(b.run('echoVisible([{role:"system",parts:[{type:"command",command:"<redacted-token>"}]}], {token:2,after:0,command:true})'),false);
});

 test('打码：通知忽略事件旧原文，并清除旧折叠存储', () => {
  const store=new Map([['detailsOpen',JSON.stringify({'cmdout:FAKE_OLD_SECRET':true})]]);
  const b=boot(undefined,{}, {getItem:key=>store.get(key),setItem:(key,val)=>store.set(key,val),removeItem:key=>store.delete(key)});
  b.run('alertOn=()=>true; sessions=[{id:"sid",title:"FAKE_OLD_SECRET"}]; maybeNotify({type:"hosted_turn_done",session:"sid",data:{status:"failed",error:"FAKE_OLD_SECRET",result:"FAKE_OLD_SECRET"}})');
  assert.match(b.node('toasts').innerHTML,/任务失败/);
  assert.doesNotMatch(b.node('toasts').innerHTML,/FAKE_OLD_SECRET/);
  assert.equal(store.has('detailsOpen'),false);
  const draw = text => b.run(`convHtml([{role:"system",ts:12,parts:[{type:"command_output",text:${JSON.stringify(text)}}]}])`);
  const key = markup => markup.match(/data-dkey="([^"]+)"/)[1];
  assert.equal(key(draw('FAKE_OLD_SECRET')),key(draw('<redacted-token>')));
  b.context.key=key(draw('FAKE_OLD_SECRET'));
  b.run('detailsOpen[key]=true; saveDetailsOpen()');
  assert.doesNotMatch(JSON.stringify([...store]),/FAKE_OLD_SECRET/);
});

 test('打码：审批选项按序号提交，不把打码标签当原始答案', async () => {
  const bodies=[];
  const b=boot(async (url,opts)=>{bodies.push([url,JSON.parse(opts.body)]);return response({});});
  b.run('load=()=>{}');
  const ask = {id:'a',kind:'choice',answers_indexed:true,questions:[{question:'<redacted-token>',options:[{label:'<redacted-token>'},{label:'<redacted-token>'}]}]};
  b.context.ask=ask;
  const form=b.run('interactionHtml(ask)');
  assert.match(form,/data-option="0".*data-option="1"/s);
  assert.doesNotMatch(form,/data-label=|data-q=/);
  const question=(value, indices)=>({dataset:{},querySelector:()=>({value}),querySelectorAll:()=>indices.map(i=>({dataset:{option:String(i)}}))});
  b.context.card={dataset:{iid:'a',choice:'indexed'},querySelectorAll:sel=>sel==='.choice-q'?[question('',[0,1]),question('自由文本',[])]:[]};
  await b.run('respondInteraction(card,"choice-submit")');
  assert.deepEqual(bodies,[['/interactions/a/respond',{behavior:'allow',answers_indexed:[{options:[0,1]},{free:'自由文本'}]}]]);
  b.run('ask.preview={unavailable:true,text:"FAKE_OLD_SECRET"}');
  const unavailable=b.run('interactionHtml(ask)');
  assert.match(unavailable,/跳过/);
  assert.doesNotMatch(unavailable,/choice-submit|FAKE_OLD_SECRET/);
});

 test('打码：短或空的新流帧覆盖旧值，迟到快照和旧任务不能复活旧文本', () => {
  const b=boot(); b.context.setTimeout=()=>0;
  b.run(`view={session:"a"};
    handleSseMessage({type:"turn_delta",session:"a",data:{hosted:"h",job:"j",revision:5,text:"旧的长文本"}});
    handleSseMessage({type:"turn_delta",session:"a",data:{hosted:"h",job:"j",revision:6,text:""}});
    handleSseMessage({type:"snapshot",session:"a",data:{session:{id:"a"},live:{hosted:"h",job:"j",revision:5,text:"旧的长文本"}}});
    applyStreamPart({hosted:"h",job:"j",id:"p",phase:"delta",revision:7,text:"旧的长文本"});
    applyStreamPart({hosted:"h",job:"j",id:"p",phase:"done",revision:8,text:"短"});
    applyStreamPart({hosted:"h",job:"j",id:"p",phase:"done",revision:7,text:"旧的长文本"});
    applyToolOutput({job:"j",tool_use_id:"t",task_id:"old",generation:1,revision:9,text:"旧的长文本",bytes:100});
    applyLiveOutputs([{job:"j",tool_use_id:"t",task_id:"new",generation:2,revision:1,text:"",bytes:0}]);
    applyLiveOutputs([{job:"j",tool_use_id:"t",task_id:"old",generation:1,revision:10,text:"旧的长文本",bytes:200}]);`);
  assert.equal(b.run('liveText'),'');
  assert.equal(b.run('liveParts.get("p").text'),'短');
  assert.equal(b.run('liveOutputs.get("t").text'),'');
  assert.equal(b.run('liveOutputs.get("t").task_id'),'new');
});

test('打码：Markdown 占位符作为字面文本，打码路径不再生成链接', () => {
  const marked = require('../static/marked.min.js');
  const b=boot(undefined,{marked,DOMPurify:{sanitize:markup=>markup.replace(/<redacted-[^>]+>/g,'')}});
  const rendered=b.run('md("正文 <redacted-token> / `<redacted-private-key>`")');
  assert.match(rendered,/正文 &lt;redacted-token&gt;/);
  assert.match(rendered,/<code>&lt;redacted-private-key&gt;<\/code>/);
  const link = {href:'https://host.test/%3Credacted-token%3E',textContent:'文件',
    getAttribute(){return this.href;},removeAttribute(){delete this.href;}};
  b.context.links={querySelectorAll:selector=>selector==='a[href]'?[link]:[]};
  b.run('rewriteConvLinks(links, "")');
  assert.equal(link.href,undefined);
});

test('修复：文件只追加旧工具结果也能更新，代次变化时即使等长也整页重取', async () => {
  const tool={type:'tool',name:'Bash',tool_use_id:'old'};
  const messages=[{role:'assistant',ts:1,parts:[tool]}, ...Array.from({length:30},(_,i)=>say('user','m'+i,i+2))];
  const calls=[];
  let generation='v1';
  const b=convBoot(url=>{
    if(!url.includes('/messages?')) return;
    calls.push(url);
    const page={generation,start:0,total:31,end:31,size:100};
    if(url.endsWith('?limit=100')) return pageOf({...page,messages:generation==='v1'?messages:[say('user','新版',1)]});
    return pageOf({...page,size:110,messages:[],updates:[{...tool,result:{text:'ok'}}]});
  });
  await b.run('renderConversation("a",true)');
  await b.run('renderConversation("a",false)');
  assert.equal(calls.length,2);
  assert.match(calls[1],/&reconcile=old$/);
  assert.equal(b.run('convState.msgs[0].parts[0].result.text'),'ok');
  generation='v2';
  await b.run('renderConversation("a",false)');
  assert.equal(calls.length,4);
  assert.equal(b.run('convState.generation'),'v2');
  assert.equal(b.run('convState.msgs[0].parts[0].text'),'新版');
});

test('修复：历史回填不建未读基线；用量警告与统计进度并存', () => {
  const b=boot();
  b.run('renderMain=()=>{}; applySessions([{id:"a",backfilling:true,last_turn_end_at:1}])');
  assert.equal(b.run('turnEndHighWater.has("a")'),false);
  b.run('applySessions([{id:"a",last_turn_end_at:20}])');
  assert.equal(b.run('unreadSessions.has("a")'),false);
  b.run('applySessions([{id:"a",last_turn_end_at:21}])');
  assert.equal(b.run('unreadSessions.has("a")'),true);
  assert.match(b.run('usageHtml({pending:2,warning:"<旧历史>"})'),/统计中.*&lt;旧历史&gt;/);
});

test('修复：两页缺任一 Markdown 依赖时只显示转义文本，保留原始下载', async () => {
  const meta={ok:true,name:'x.md',kind:'markdown',path:'/x.md',size:2000000};
  const text='<img src=x onerror=bad>';
  for(const extra of [{marked:{parse(){throw Error('不能调用');}}},{DOMPurify:{sanitize:s=>s}}]){
    const b=boot(undefined,extra);
    const preview=bootPreview(meta,text,extra); await settle();
    assert.equal(b.run(`md(${JSON.stringify(text)})`),'<pre>&lt;img src=x onerror=bad&gt;</pre>');
    assert.equal(preview.node('pv-main').innerHTML,'<pre>&lt;img src=x onerror=bad&gt;</pre>');
    assert.equal(preview.node('pv-raw').href,'/file?path=%2Fx.md&download=1');
  }
});

test('修复：两页路径拼接保留 POSIX 根、盘符及 UNC 共享根', () => {
  const b=boot();
  for(const page of [html,previewHtml]) assert.match(page,/src="\/static\/local-path.js"/);
  for(const [p,cwd,want] of [
    ['./a.md','/','/a.md'],['../a.md','/tmp/docs','/tmp/a.md'],['/abs/a.md','/tmp','/abs/a.md'],
    ['../../a.md','D:/tmp','D:/a.md'],['../../../a.md','//srv/share/a','//srv/share/a.md'],
    ['\\\\srv\\share\\a.md','D:/tmp','//srv/share/a.md'],
  ]) for(const fn of ['codePathFromText','localPathFromHref'])
    assert.equal(b.run(`${fn}(${JSON.stringify(p)},${JSON.stringify(cwd)})`),want);
  assert.equal(b.run('localPathFromHref("F:/a%20b.md", "/tmp")'),'F:/a b.md');
});

test('增量刷新：重取请求被拒时退回只追加', async () => {
  for(const fail of ['reject', 'not-json', 'http']){
    const server = {messages: [say('user', '跑个长命令', 1),
      {role:'assistant', ts:2, parts:[{type:'tool', name:'Bash', tool_use_id:'t1', input_data:{command:'sleep 9'}}]}]};
    const b = convBoot(url => {
      if(url === '/sessions/a/messages?limit=100') return pageOf({size:20, total:2, end:2, start:0, messages:server.messages});
      if(url === '/sessions/a/messages?from=2&limit=500&reconcile=t1'){
        server.messages.push(say('assistant', 'DONE', 3));
        return pageOf({size:30, total:3, end:3, start:2, messages:[server.messages[2]]});
      }
      if(url === '/sessions/a/messages?from=0&limit=500'){
        if(fail === 'reject') return Promise.reject(Error('offline'));                     // 超时、断网
        if(fail === 'not-json') return {ok:true, status:200, json:async () => { throw new SyntaxError('Unexpected token <'); }};
        return {ok:false, status:503, json:async () => ({error:'busy'})};
      }
    });
    await b.run('renderConversation("a",true)');
    await b.run('renderConversation("a",false)');
    assert.deepEqual(convTexts(b), ['跑个长命令', 't1', 'DONE'], `${fail}：新消息照常追加，不抛`);
    assert.equal(b.run('convState.cursor'), 3);
    assert.equal(b.run('convState.total'), 3);
  }
});

test('增量刷新：服务端下标前移后按身份对齐，不插入重复消息', async () => {
  // 本地 5 条（服务端下标 0-4）。之后服务端在窗口前面并入 3 条（别的标签页加载更早、
  // 旧结果并入工具条目都会挪动下标）：旧游标 5 起取回的“新消息”其实是挪了位置的最后 3 条
  const local = [1, 2, 3, 4, 5].map(ts => say('user', 'm' + ts, ts));
  const prepended = ['p1', 'p2', 'p3'].map((text, i) => say('assistant', text, 10 + i));
  const b = convBoot(url => {
    if(url === '/sessions/a/messages?limit=100') return pageOf({size:20, total:5, end:5, start:0, messages:local});
    if(url === '/sessions/a/messages?from=5&limit=500')
      return pageOf({size:30, total:8, end:8, start:5, messages:[...prepended, ...local].slice(5)});
    if(url === '/sessions/a/messages?from=0&limit=500')
      return pageOf({size:30, total:8, end:8, start:0, messages:[...prepended, ...local]});
  });
  await b.run('renderConversation("a",true)');
  assert.equal(b.run('convState.msgs.length'), 5);
  await b.run('renderConversation("a",false)');
  assert.deepEqual(convTexts(b), ['m1', 'm2', 'm3', 'm4', 'm5'], '还是那 5 条，没有重复');
  assert.equal(b.run('convState.start'), 3, '窗口起点随下标前移');
  assert.equal(b.run('convState.cursor'), 8);
  assert.equal(b.run('convState.total'), 8);
});

test('增量刷新：服务端下标后移时同样对齐', async () => {
  // 本地是长对话里起点为 3 的一段。之后服务端把窗口前面的 2 条并进更早的工具条目（下标后移 2），
  // 又来了 3 条新消息：旧游标 8 起取回 1 条“新消息”，进入重取
  const local = [1, 2, 3, 4, 5].map(ts => say('user', 'm' + ts, ts));
  const fresh = ['n1', 'n2', 'n3'].map((text, i) => say('assistant', text, 10 + i));
  const b = convBoot(url => {
    if(url === '/sessions/a/messages?limit=100') return pageOf({size:20, total:8, end:8, start:3, messages:local});
    if(url === '/sessions/a/messages?from=8&limit=500') return pageOf({size:40, total:9, end:9, start:8, messages:[fresh[2]]});
    if(url === '/sessions/a/messages?from=3&limit=500')
      return pageOf({size:40, total:9, end:9, start:3, messages:[...local.slice(2), ...fresh]});
  });
  await b.run('renderConversation("a",true)');
  assert.equal(b.run('convState.start'), 3);
  await b.run('renderConversation("a",false)');
  assert.deepEqual(convTexts(b), ['m1', 'm2', 'm3', 'm4', 'm5', 'n1', 'n2', 'n3'], '窗口前面的 m1、m2 不丢，也不重复');
  assert.equal(b.run('convState.start'), 1);
  assert.equal(b.run('convState.cursor'), 9);
  assert.equal(b.run('convState.total'), 9);
});

test('增量刷新：本地最后一条在服务端找不到时退回只追加', async () => {
  const server = {messages: [say('user', '跑个长命令', 1),
    {role:'assistant', ts:2, parts:[{type:'tool', name:'Bash', tool_use_id:'t1', input_data:{command:'sleep 9'}}]}]};
  const b = convBoot(url => {
    if(url === '/sessions/a/messages?limit=100') return pageOf({size:20, total:2, end:2, start:0, messages:server.messages});
    if(url === '/sessions/a/messages?from=2&limit=500&reconcile=t1'){
      server.messages.push(say('assistant', 'DONE', 3));
      return pageOf({size:30, total:3, end:3, start:2, messages:[server.messages[2]]});
    }
    // 重取拿回的窗口里没有本地最后那条（服务端缓存重建、列表被改写）：按位置硬替换会把已加载的消息换掉
    if(url === '/sessions/a/messages?from=0&limit=500')
      return pageOf({size:30, total:3, end:3, start:0,
        messages:[say('user', '别的对话', 7), say('assistant', 'x', 8), server.messages[2]]});
  });
  await b.run('renderConversation("a",true)');
  await b.run('renderConversation("a",false)');
  assert.deepEqual(convTexts(b), ['跑个长命令', 't1', 'DONE'], '对不上就只追加：已加载的消息与新消息都不丢');
  assert.equal(b.run('convState.cursor'), 3);
});

test('增量刷新：本地窗口的前段被别的页面并入更早的条目时，重新取最近一页', async () => {
  // 本地窗口开头的 o1、o2 是旧窗口里的独立工具结果。另一个页面「加载更早」后，它们被并成一个
  // 更早的工具条目 p1，随后来了 1 条新消息：服务端在本地最后一条之前只有 3 条，本地却有 4 条，
  // 对齐算出来的窗口起点是负的（会让「加载更早」取错位置）。窗口不长时重取的那一段覆盖整个窗口，
  // 查得出来——本地已经对不上服务端，按截断处理，不留下已不存在的 o1
  const local = ['o1', 'o2', 'm3', 'm4', 'm5'].map((text, i) => say('assistant', text, i + 1));
  // 服务端当前的列表：p1（并入了 o1、o2），后面几条还是原来那些消息，再加 1 条新的
  const server = [say('assistant', 'p1', 101), ...local.slice(2), say('assistant', 'n1', 103)];
  const pageOfRange = (start, messages) => pageOf({size:30, total:5, end:5, start, messages});
  let first = true;
  const b = convBoot(url => {
    if(url === '/sessions/a/messages?limit=100'){
      // 首屏是旧的窗口；对不上之后重取最近一页拿到服务端当前的列表
      const out = first ? pageOf({size:20, total:5, end:5, start:0, messages:local})
                        : pageOfRange(0, server);
      first = false;
      return out;
    }
    if(url === '/sessions/a/messages?from=5&limit=500') return pageOfRange(5, [server[4]]);
    if(url === '/sessions/a/messages?from=0&limit=500') return pageOfRange(0, server);
  });
  await b.run('renderConversation("a",true)');
  assert.equal(b.run('convState.start'), 0);
  await b.run('renderConversation("a",false)');
  assert.deepEqual(convTexts(b), ['p1', 'm3', 'm4', 'm5', 'n1'], '已不存在的 o1 不留在页面上，新消息不丢');
  assert.equal(b.run('convState.start'), 0);
  assert.equal(b.run('convState.cursor'), 5);
});

test('增量刷新：tail 条数不足时回退', async () => {
  const server = {messages: [say('user', 'a', 1), say('assistant', 'b', 2), say('user', 'c', 3)]};
  const b = convBoot(url => {
    if(url === '/sessions/a/messages?limit=100') return pageOf({size:20, total:3, end:3, start:0, messages:server.messages});
    if(url === '/sessions/a/messages?from=3&limit=500'){
      server.messages.push(say('assistant', 'DONE', 4));
      return pageOf({size:30, total:4, end:4, start:3, messages:[server.messages[3]]});
    }
    if(url === '/sessions/a/messages?from=0&limit=500') return pageOf({size:30, total:4, end:4, start:0, messages:[server.messages[2]]});
  });
  await b.run('renderConversation("a",true)');
  await b.run('renderConversation("a",false)');
  assert.deepEqual(convTexts(b), ['a', 'b', 'c', 'DONE'], '重取的条数盖不住要替换的那一段：退回只追加');
  assert.equal(b.run('convState.cursor'), 4);
});

test('增量刷新：加载更早之后重取，start 与 cursor 保持一致', async () => {
  // 大转录首次只给尾部窗口；加载更早时服务端把窗口里的孤儿结果并进前面块的工具调用：
  // 并入 2 条、吸走 1 条，净位移 1，页面按同一规则合并
  const tool = {role:'assistant', ts:1, parts:[{type:'tool', name:'Bash', tool_use_id:'t1', input_data:{command:'sleep 9'},
    result:{type:'tool_result', tool_use_id:'t1', text:'ok'}}]};
  const earlier = [say('user', '跑', 0), tool];
  const tail = () => [{role:'tool', ts:2, parts:[{type:'tool_result', tool_use_id:'t1', text:'ok'}]},
    say('user', '继续', 3), say('assistant', '好', 4)];
  let extra = [];
  const b = convBoot(url => {
    if(url === '/sessions/a/messages?limit=100') return pageOf({size:100, total:3, end:3, start:0, has_more:true, messages:tail()});
    if(url === '/sessions/a/messages?before=0&limit=100')
      return pageOf({size:100, total:5, end:2, start:0, shift:1, has_more:false, messages:earlier});
    if(url === '/sessions/a/messages?from=4&limit=500') return pageOf({size:120, total:5, end:5, start:4, messages:extra});
    if(url === '/sessions/a/messages?from=0&limit=500')
      return pageOf({size:120, total:5, end:5, start:0, messages:[...earlier, ...tail().slice(1), ...extra]});
  });
  await b.run('renderConversation("a",true)');
  assert.equal(b.run('convState.hasMore'), true);
  await b.run('loadEarlier()');
  assert.deepEqual(convTexts(b), ['跑', 't1', '继续', '好'], '孤儿结果并进工具条目');
  assert.equal(b.run('convState.start'), 0);
  assert.equal(b.run('convState.cursor'), 4);
  extra = [say('assistant', 'DONE', 5)];
  await b.run('renderConversation("a",false)');
  assert.deepEqual(convTexts(b), ['跑', 't1', '继续', '好', 'DONE']);
  assert.equal(b.run('convState.start + convState.msgs.length'), 5);
  assert.equal(b.run('convState.cursor'), 5);
  assert.equal(b.run('convState.total'), 5);
});

test('重新加载按钮提交 JSON 请求、等待事件后刷新并恢复', async () => {
  const calls=[];
  const b=boot(async (url, opts={}) => {
    if(url==='/sessions/reload'){
      calls.push([opts.method, opts.headers['Content-Type'], opts.body]);
      return {ok:true, status:202, json:async()=>({queued:true, pending:false})};
    }
    if(url==='/sessions') return response([]);
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = () => 0;
  const btn=b.node('reloadbtn');
  assert.match(html, /id="reloadbtn"/);
  assert.equal(b.run('SSE_TYPES.includes("sessions_reloaded")'), true);
  btn.dispatchEvent({type:'click'});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [['POST', 'application/json', '{}']]);
  assert.equal(btn.disabled, true);
  b.run('handleSseMessage({type:"sessions_reloaded", data:{added:2,removed:1,kept:0,partial:false,total:1}})');
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));   // 等 load() 的 finally 写入结果
  assert.equal(btn.disabled, false);
  assert.match(b.node('updated').textContent, /新增 2/);
  assert.match(b.node('updated').textContent, /移除 1/);
});

test('重新加载失败写回错误并恢复按钮', async () => {
  const b=boot(async (url, opts={}) => {
    if(url==='/sessions/reload') return {ok:false, status:503, json:async()=>({error:'转录目录不可用'})};
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = () => 0;
  const btn=b.node('reloadbtn');
  btn.dispatchEvent({type:'click'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(btn.disabled, false);
  assert.match(b.node('err').textContent, /转录目录不可用/);
});

test('重载后当前会话消失会退回项目列表', async () => {
  const b=boot(async (url) => {
    if(url==='/sessions') return response([]);
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = () => 0;
  b.run('renderConversation = () => {}; view = {project:"/p", session:"sid-a", new:false}; sessions = [{id:"sid-a", project:"/p"}];');
  b.run('handleSseMessage({type:"sessions_reloaded", data:{added:0,removed:1,kept:0,partial:false,total:0}})');
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(b.run('view.session'), null);
  assert.equal(b.run('view.project'), null);
});
