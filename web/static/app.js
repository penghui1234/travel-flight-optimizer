// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/* CYTS static frontend: API Gateway + Cognito + CloudFront */
const $ = (s) => document.querySelector(s);
const app = $('#app');
const state = { config: {}, token: localStorage.getItem('cyts_access_token'), timer: null, user: null };

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function apiBase() { return (state.config.api_base_url || window.location.origin).replace(/\/$/, ''); }
function authEnabled() { return Boolean(state.config.cognito_user_pool_id && state.config.cognito_client_id && state.config.cognito_region); }
function cognitoBase() { return `https://cognito-idp.${state.config.cognito_region}.amazonaws.com/`; }
function setHeader() {
  const logout = $('#logout');
  const admin = $('#admin');
  const userInfo = $('#userInfo');
  if (logout) logout.classList.toggle('hidden', !state.token);
  if (admin) admin.classList.toggle('hidden', !state.user?.is_admin);
  if (userInfo) {
    const email = state.user?.email || '';
    const role = state.user?.is_admin ? '管理员' : '用户';
    userInfo.textContent = email ? `${email}（${role}）` : '';
    userInfo.classList.toggle('hidden', !email || !state.token);
    userInfo.title = email ? `${email}（${role}）` : '';
  }
}
function clearAuth() {
  localStorage.removeItem('cyts_access_token');
  state.token = null; state.user = null;
  clearInterval(state.timer);
  setHeader();
}
function friendlyAuthError(error) {
  const messages = {
    UsernameExistsException: '该邮箱已经注册，请直接登录或找回密码。',
    UserNotFoundException: '邮箱或密码不正确。',
    NotAuthorizedException: '邮箱或密码不正确。',
    CodeMismatchException: '验证码不正确，请重新输入。',
    ExpiredCodeException: '验证码已过期，请重新获取。',
    InvalidPasswordException: '密码至少 8 位，并包含大小写字母和数字。',
    LimitExceededException: '操作过于频繁，请稍后再试。',
    InvalidParameterException: '提交的信息不符合要求，请检查后重试。',
  };
  return messages[error.code] || error.message || '认证操作失败，请稍后重试。';
}
async function cognitoCall(target, payload) {
  const response = await fetch(cognitoBase(), {
    method: 'POST',
    headers: {'Content-Type': 'application/x-amz-json-1.1', 'X-Amz-Target': `AWSCognitoIdentityProviderService.${target}`},
    body: JSON.stringify(payload),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.message || data.Message || 'Cognito 请求失败');
    error.code = String(data.__type || data.code || '').split('#').pop();
    throw error;
  }
  return data;
}
async function loginWithPassword(email, password) {
  const data = await cognitoCall('InitiateAuth', {
    AuthFlow: 'USER_PASSWORD_AUTH', ClientId: state.config.cognito_client_id,
    AuthParameters: {USERNAME: email.trim().toLowerCase(), PASSWORD: password},
  });
  if (!data.AuthenticationResult?.IdToken) throw new Error('登录需要额外验证，请联系管理员。');
  state.token = data.AuthenticationResult.IdToken;
  localStorage.setItem('cyts_access_token', state.token);
  await loadCurrentUser();
}
async function registerUser(email, password) {
  return cognitoCall('SignUp', {
    ClientId: state.config.cognito_client_id,
    Username: email.trim().toLowerCase(), Password: password,
    UserAttributes: [{Name: 'email', Value: email.trim().toLowerCase()}],
  });
}
async function confirmSignup(email, code) {
  return cognitoCall('ConfirmSignUp', {ClientId: state.config.cognito_client_id, Username: email, ConfirmationCode: code.trim()});
}
async function requestPasswordReset(email) {
  return cognitoCall('ForgotPassword', {ClientId: state.config.cognito_client_id, Username: email.trim().toLowerCase()});
}
async function confirmPasswordReset(email, code, password) {
  return cognitoCall('ConfirmForgotPassword', {ClientId: state.config.cognito_client_id, Username: email.trim().toLowerCase(), ConfirmationCode: code.trim(), Password: password});
}
async function loadCurrentUser() {
  const user = await api('/api/auth/me');
  state.user = user;
  setHeader();
  if (user.status !== 'active') renderPending();
  else {
    const hash = location.hash.slice(1).split('/');
    if (hash[0] === 'session' && hash[1]) renderSession(decodeURIComponent(hash[1]));
    else if (hash[0] === 'admin' && user.is_admin) renderAdmin();
    else renderHome();
  }
  return user;
}
function logout() { clearAuth(); renderLogin('已退出登录。'); }
async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.token) headers.set('Authorization', `Bearer ${state.token}`);
  const response = await fetch(`${apiBase()}${path}`, {...options, headers});
  const text = await response.text();
  let data; try { data = text ? JSON.parse(text) : {}; } catch (_) { data = {raw:text}; }
  if (response.status === 401) { clearAuth(); renderLogin('登录已失效，请重新登录。'); const error = new Error(data.error || '登录已失效'); error.code = data.code; error.status = 401; throw error; }
  if (!response.ok) { const error = new Error(data.error || `请求失败 (${response.status})`); error.code = data.code; error.status = response.status; throw error; }
  return data;
}
function showError(error) { app.innerHTML = `<div class="error">${esc(error.message || error)}</div>`; }
function statusLabel(step) {
  return ({extracting:'数据准备中',review_constraints:'待核对规则',review_resources:'待核对资源',reviewing_resources:'待核对资源',solving:'分配中',done:'待确认结果',finished:'已完成',failed:'失败'}[step] || step || '未知');
}
function authCard(title, body) { return `<div class="card login"><h2>${title}</h2>${body}</div>`; }
function renderLogin(message = '') {
  clearInterval(state.timer); setHeader();
  app.innerHTML = authCard('登录', `${message ? `<div class="info">${esc(message)}</div>` : ''}<form id="loginForm"><input id="loginEmail" type="email" placeholder="邮箱" autocomplete="email" required style="width:100%;margin:6px 0"><input id="loginPassword" type="password" placeholder="密码" autocomplete="current-password" required style="width:100%;margin:6px 0"><button class="btn primary" style="margin-top:8px;width:100%">登录</button></form><div class="actions" style="justify-content:center"><button class="btn muted" id="goRegister">注册</button><button class="btn muted" id="goForgot">找回密码</button></div>`);
  $('#loginForm').onsubmit = async e => { e.preventDefault(); const button=e.target.querySelector('button'); button.disabled=true; try { await loginWithPassword($('#loginEmail').value, $('#loginPassword').value); } catch(err) { button.disabled=false; showError(new Error(friendlyAuthError(err))); } };
  $('#goRegister').onclick = renderRegister; $('#goForgot').onclick = renderForgot;
}
function renderRegister(message = '') {
  setHeader();
  app.innerHTML = authCard('注册账号', `${message ? `<div class="info">${esc(message)}</div>` : '<p class="small">注册后需要验证邮箱，并等待管理员激活。</p>'}<form id="registerForm"><input id="registerEmail" type="email" placeholder="邮箱" autocomplete="email" required style="width:100%;margin:6px 0"><input id="registerPassword" type="password" placeholder="密码（至少 8 位，含大小写字母和数字）" autocomplete="new-password" required style="width:100%;margin:6px 0"><input id="registerPassword2" type="password" placeholder="再次输入密码" autocomplete="new-password" required style="width:100%;margin:6px 0"><button class="btn primary" style="margin-top:8px;width:100%">注册</button></form><div class="actions" style="justify-content:center"><button class="btn muted" id="backLogin">返回登录</button></div>`);
  $('#registerForm').onsubmit = async e => { e.preventDefault(); const email=$('#registerEmail').value.trim().toLowerCase(); const password=$('#registerPassword').value; const password2=$('#registerPassword2').value; const button=e.target.querySelector('button'); if(password!==password2){showError(new Error('两次输入的密码不一致。'));return;} button.disabled=true; try { await registerUser(email,password); renderConfirmSignup(email); } catch(err) { button.disabled=false; showError(new Error(friendlyAuthError(err))); } };
  $('#backLogin').onclick=()=>renderLogin();
}
function renderConfirmSignup(email) {
  setHeader();
  app.innerHTML = authCard('确认邮箱', `<p class="small">验证码已发送到 ${esc(email)}，请输入验证码完成注册。</p><form id="confirmForm"><input id="confirmCode" type="text" inputmode="numeric" placeholder="邮箱验证码" required style="width:100%;margin:10px 0"><button class="btn primary" style="width:100%">确认邮箱</button></form><div class="actions" style="justify-content:center"><button class="btn muted" id="backLogin">返回登录</button></div>`);
  $('#confirmForm').onsubmit = async e => { e.preventDefault(); try { await confirmSignup(email,$('#confirmCode').value); renderLogin('邮箱已确认。登录后还需要等待管理员激活。'); } catch(err) { showError(new Error(friendlyAuthError(err))); } };
  $('#backLogin').onclick=()=>renderLogin();
}
function renderForgot(message = '') {
  setHeader();
  app.innerHTML = authCard('找回密码', `${message ? `<div class="info">${esc(message)}</div>` : ''}<form id="forgotForm"><input id="forgotEmail" type="email" placeholder="注册邮箱" required style="width:100%;margin:6px 0"><button class="btn primary" style="margin-top:8px;width:100%">发送验证码</button></form><div class="actions" style="justify-content:center"><button class="btn muted" id="backLogin">返回登录</button></div>`);
  $('#forgotForm').onsubmit = async e => { e.preventDefault(); try { const email=$('#forgotEmail').value.trim().toLowerCase(); await requestPasswordReset(email); renderResetPassword(email); } catch(err) { showError(new Error(friendlyAuthError(err))); } };
  $('#backLogin').onclick=()=>renderLogin();
}
function renderResetPassword(email) {
  setHeader();
  app.innerHTML = authCard('设置新密码', `<p class="small">验证码已发送到 ${esc(email)}。</p><form id="resetForm"><input id="resetCode" type="text" inputmode="numeric" placeholder="验证码" required style="width:100%;margin:6px 0"><input id="resetPassword" type="password" placeholder="新密码（至少 8 位，含大小写字母和数字）" required style="width:100%;margin:6px 0"><input id="resetPassword2" type="password" placeholder="再次输入新密码" required style="width:100%;margin:6px 0"><button class="btn primary" style="margin-top:8px;width:100%">保存新密码</button></form>`);
  $('#resetForm').onsubmit = async e => { e.preventDefault(); if($('#resetPassword').value!==$('#resetPassword2').value){showError(new Error('两次输入的密码不一致。'));return;} try { await confirmPasswordReset(email,$('#resetCode').value,$('#resetPassword').value); renderLogin('密码已重置，请登录。'); } catch(err) { showError(new Error(friendlyAuthError(err))); } };
}
function renderPending() {
  setHeader();
  const disabled = state.user?.status === 'disabled';
  app.innerHTML = authCard(disabled ? '账号已停用' : '等待管理员激活', `<p>账号 <b>${esc(state.user?.email || '')}</b> ${disabled ? '已被管理员停用，暂不能使用系统。' : '已完成注册，但还没有被管理员激活。'}</p>${disabled ? '' : '<p class="small" style="margin-top:10px">激活后请重新登录即可使用系统。</p>'}<div class="actions" style="justify-content:center"><button class="btn muted" id="pendingLogout">退出登录</button></div>`);
  $('#pendingLogout').onclick=logout;
}
async function adminAction(sub, action) {
  try {
    await api(`/api/admin/users/${encodeURIComponent(sub)}`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({action})});
    renderAdmin();
  } catch (err) { showError(err); }
}
function renderAdmin() {
  clearInterval(state.timer); setHeader(); location.hash='admin';
  app.innerHTML = `<div class="card"><h2>用户管理</h2><p class="small">新注册用户必须经管理员激活后才能使用系统；管理员也可以授权其他用户成为管理员。</p><div id="adminUsers" class="spinner">加载中…</div><div class="actions"><button class="btn muted" id="adminBack">返回首页</button></div></div>`;
  $('#adminBack').onclick=()=>{location.hash='';renderHome();};
  api('/api/admin/users').then(data => {
    const users = data.users || [];
    $('#adminUsers').outerHTML = users.length ? `<div class="table-wrap"><table><tr><th>邮箱</th><th>状态</th><th>角色</th><th>注册时间</th><th>操作</th></tr>${users.map(user => {
      const protectedUser = user.default_admin;
      const statusAction = user.status === 'active' ? (protectedUser ? '' : `<button class="btn danger" data-user-action="disable" data-user-sub="${esc(user.sub)}">停用</button>`) : `<button class="btn success" data-user-action="activate" data-user-sub="${esc(user.sub)}">激活</button>`;
      const roleAction = user.role === 'admin' ? (protectedUser ? '' : `<button class="btn danger" data-user-action="revoke_admin" data-user-sub="${esc(user.sub)}">取消管理员</button>`) : `<button class="btn primary" data-user-action="grant_admin" data-user-sub="${esc(user.sub)}">设为管理员</button>`;
      return `<tr><td>${esc(user.email)}${protectedUser?' <span class="badge">默认管理员</span>':''}</td><td>${esc(user.status)}</td><td>${esc(user.role)}</td><td>${esc((user.created_at||'').slice(0,19).replace('T',' '))}</td><td style="white-space:nowrap">${statusAction} ${roleAction}</td></tr>`;
    }).join('')}</table></div>` : '<p class="small">暂无已确认邮箱的用户。</p>';
    document.querySelectorAll('[data-user-action]').forEach(button => button.onclick=()=>adminAction(button.dataset.userSub,button.dataset.userAction));
  }).catch(showError);
}
async function renderHome() {
  setHeader();
  app.innerHTML = `<div class="card"><h2>新建分配任务</h2><form id="uploadForm"><p>规则表</p><input type="file" name="rules" accept=".xlsx" required><p style="margin-top:10px">航班表</p><input type="file" name="hb" accept=".xlsx" required><div class="actions"><button class="btn primary">开始</button></div></form></div><div class="card"><h2>历史任务<span style="font-size:.75rem;color:#94a3b8;font-weight:400;margin-left:6px">（管理员可查看所有任务）</span></h2><div id="sessions" class="spinner">加载中…</div></div>`;
  $('#uploadForm').onsubmit = async e => { e.preventDefault(); const button = e.target.querySelector('button'); button.disabled = true; button.textContent = '上传中…'; try { const data = await api('/api/upload', {method:'POST', body:new FormData(e.target)}); openSession(data.session_id); } catch (err) { button.disabled=false; button.textContent='开始'; showError(err); } };
  try { const sessions = await api('/api/sessions'); $('#sessions').outerHTML = sessions.length ? `<div class="table-wrap"><table><tr><th>任务编号</th><th>创建时间</th><th>创建者</th><th>状态</th><th></th></tr>${sessions.map(s => `<tr><td>${esc(s.session_id)}</td><td>${esc((s.created_at||'').slice(0,19).replace('T',' '))}</td><td>${esc(s.owner_email || '—')}</td><td><span class="badge">${esc(statusLabel(s.step))}</span></td><td><button class="btn primary" data-sid="${esc(s.session_id)}">查看</button><button class="btn danger" data-delete-sid="${esc(s.session_id)}" style="margin-left:6px">删除</button></td></tr>`).join('')}</table></div>` : '<p class="small">暂无任务</p>'; document.querySelectorAll('[data-sid]').forEach(b => b.onclick=()=>openSession(b.dataset.sid)); document.querySelectorAll('[data-delete-sid]').forEach(b => b.onclick=async()=>{const sid=b.dataset.deleteSid;if(!confirm(`确定删除任务 ${sid} 及其全部数据吗？此操作不可恢复。`))return;b.disabled=true;b.textContent='删除中…';try{await api(`/api/session/${encodeURIComponent(sid)}/delete`,{method:'POST'});renderHome();}catch(err){b.disabled=false;b.textContent='删除';showError(err);}}); } catch (err) { showError(err); }
}
function openSession(sid) { window.location.hash = `session/${encodeURIComponent(sid)}`; renderSession(sid); }
async function renderSession(sid) {
  clearInterval(state.timer); $('#logout').classList.remove('hidden'); app.innerHTML = '<div class="card spinner">加载任务状态…</div>';
  try {
    const data = await api(`/api/session/${encodeURIComponent(sid)}`);
    const step=data.step;
    let action='';
    if(step==='review_constraints') action='<button class="btn primary" id="reviewConstraints">核对规则</button>';
    else if(step==='review_resources'||step==='reviewing_resources') action='<button class="btn primary" id="reviewResources">核对资源</button>';
    else if(step==='done'||step==='finished') action='<button class="btn success" id="showResult">查看结果</button>';
    else if(step!=='failed') action='<p class="small">页面将自动刷新状态。</p>';
    const failure = data.failure;
    const failureHtml = step === 'failed' ? `<div class="failure-detail" style="margin-top:14px;padding:12px;background:#fef2f2;color:#991b1b;border-left:4px solid #dc2626;border-radius:6px;text-align:left">
      <p><b>失败阶段：</b>${esc(failure?.step || '工作流')}</p>
      <pre style="white-space:pre-wrap;word-break:break-word;max-height:320px;overflow:auto">${esc(failure?.message || '未能读取具体失败原因，请检查任务日志。')}</pre>
    </div>` : '';
    app.innerHTML=`<div class="card"><h2>任务 <code>${esc(sid)}</code></h2><p>状态：<span class="badge">${esc(statusLabel(step))}</span>　执行状态：${esc(data.exec_status)}</p>${failureHtml}<div class="actions"><button class="btn muted" id="home">返回首页</button>${action}</div></div>`;
    $('#home').onclick=()=>{location.hash='';renderHome();};
    if($('#reviewConstraints')) $('#reviewConstraints').onclick=()=>renderConstraints(sid);
    if($('#reviewResources')) $('#reviewResources').onclick=()=>renderResources(sid);
    if($('#showResult')) $('#showResult').onclick=()=>renderResult(sid);
    if(['extracting','solving'].includes(step)) state.timer=setInterval(()=>renderSession(sid),8000);
  } catch(err) { showError(err); }
}
function descriptionMarkup(value) {
  return esc(value).replace(/数据源字段：/g, '<br>数据源字段：');
}
function pendingIssuesMarkup(validation) {
  const issues = validation && Array.isArray(validation.issues) ? validation.issues : [];
  if (!issues.length) return '';
  const issueHtml = issues.map(issue => {
    const text = typeof issue === 'string' ? issue : `${issue.constraint_id || '规则'}：${issue.issue || JSON.stringify(issue)}`;
    return `<li>${esc(text)}</li>`;
  }).join('');
  return `<section style="margin-top:20px;padding:12px 14px;background:#fff7ed;border:1px solid #fdba74;border-radius:6px;color:#9a3412;font-size:.85rem"><h3 style="margin:0 0 8px">待确认的规则描述</h3><ul style="margin:0 0 0 18px;padding:0">${issueHtml}</ul></section>`;
}
async function renderConstraints(sid) {
  try {
    const data = await api(`/api/session/${encodeURIComponent(sid)}/review/constraints`);
    const indexed = data.constraints.map((c, i) => ({c, i}));
    const hardRules = indexed.filter(({c}) => (c.kind || 'hard') === 'hard');
    const softRules = indexed.filter(({c}) => (c.kind || 'hard') !== 'hard');
    const ruleRow = ({c, i}) => {
      const kind = c.kind === 'soft' ? 'soft' : 'hard';
      return `<tr>
        <td><input type="checkbox" data-enabled="${i}" ${c.enabled===false?'':'checked'}></td>
        <td>${esc(c.id || '')}</td>
        <td>${esc(c.type||c.category)}</td>
        <td>${descriptionMarkup(c.description)}</td>
        <td><select data-kind="${i}"><option value="hard" ${kind==='hard'?'selected':''}>必须</option><option value="soft" ${kind==='soft'?'selected':''}>尽量</option></select></td>
        <td><input type="number" data-weight="${i}" value="${Number(c.weight||1)}" min="1" max="1000"></td>
      </tr>`;
    };
    const ruleSection = (title, note, rules) => `<section class="constraint-section">
      <div class="constraint-section-header"><h3>${title}</h3><span>${note}</span></div>
      <div class="table-wrap"><table><thead><tr><th>启用</th><th>编号</th><th>类型</th><th>说明</th><th>硬/软</th><th>权重</th></tr></thead><tbody>
        ${rules.length ? rules.map(ruleRow).join('') : '<tr><td colspan="6" class="small" style="text-align:center;padding:20px">暂无此类规则</td></tr>'}
      </tbody></table></div>
    </section>`;
    app.innerHTML = `<div class="card"><h2>核对规则</h2><form id="constraintsForm">${ruleSection('硬规则', '必须满足，否则无法形成有效分配', hardRules)}${ruleSection('软规则', '在满足硬规则的前提下尽量满足', softRules)}<div class="actions"><button class="btn success">确认</button><button type="button" class="btn muted" id="back">返回</button></div></form>${pendingIssuesMarkup(data.validation)}</div>`;
    $('#back').onclick=()=>renderSession(sid);
    $('#constraintsForm').onsubmit=async e=>{
      e.preventDefault();
      const constraints=data.constraints.map((c,i)=>({...c,enabled:$(`[data-enabled="${i}"]`).checked,kind:$(`[data-kind="${i}"]`).value,weight:Number($(`[data-weight="${i}"]`).value)})).filter((c,i)=>$(`[data-enabled="${i}"]`));
      try{await api(`/api/session/${encodeURIComponent(sid)}/review/constraints`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({version:data.version,constraints})});renderSession(sid);}catch(err){showError(err);}
    };
  } catch(err){showError(err);}
}
const RESOURCE_LABELS = {
  id:'编号', 属地城市:'属地城市', 性质:'性质', 出席意向:'出席意向', 职级:'职级', 可乘坐舱位:'可乘坐舱位',
  航司:'航司', 口岸:'口岸', 方向:'方向', 日期:'日期', 出发:'出发城市', 出发地:'出发地', 到达:'到达城市', 目的地:'目的地',
  起飞:'起飞时间', 起飞时间:'起飞时间', 到达时间:'到达时间', 总机位:'总机位', 团队票价:'团队票价', 税费:'税费',
  '总机位.F':'F舱总机位', '总机位.C':'C舱总机位', '总机位.Y':'Y舱总机位',
  '团队票价.F':'F舱团队票价', '团队票价.C':'C舱团队票价', '团队票价.Y':'Y舱团队票价',
  'Y舱阶梯':'Y舱阶梯（人数区间/价格）', outbound:'去程航班', return:'回程航班', 工具:'交通工具', 耗时:'耗时', 价格:'价格', 名称:'名称', 是否廉航:'是否廉航', is_lcc:'是否廉航'
};
const RESOURCE_TYPES = [
  ['person','人员'], ['flight','航班'], ['flight_pair','去返程组合'], ['connection','中转接驳'], ['airline','航空公司']
];
const RESOURCE_ADD_FIELDS = {
  person:[['id','编号','top'],['属地城市','属地城市','attrs'],['性质','性质','attrs'],['出席意向','出席意向','attrs'],['职级','职级','attrs'],['可乘坐舱位','可乘坐舱位','attrs'],['户籍号','户籍号','attrs']],
  flight:[['id','航班号','top'],['航司','航司','attrs'],['口岸','口岸','attrs'],['方向','方向','attrs'],['日期','日期','attrs'],['出发','出发城市','attrs'],['到达','到达城市','attrs'],['起飞时间','起飞时间','attrs'],['到达时间','到达时间','attrs'],['总机位.F','F舱总机位','attrs','number'],['总机位.C','C舱总机位','attrs','number'],['总机位.Y','Y舱总机位','attrs','number'],['团队票价.F','F舱团队票价','attrs','number'],['团队票价.C','C舱团队票价','attrs','number'],['团队票价.Y','Y舱团队票价','attrs','number']],
  flight_pair:[['id','编号','top'],['outbound','去程航班','top'],['return','回程航班','top']],
  connection:[['id','编号','top'],['出发','出发城市','attrs'],['口岸','到达口岸','attrs'],['工具','交通工具','attrs'],['耗时','耗时','attrs','number'],['价格','价格','attrs','number']],
  airline:[['id','航司代码','top'],['名称','航空公司名称','attrs'],['是否廉航','是否廉航','attrs','boolean'],['类型','类型','attrs'],['限制','限制','attrs']]
};
let activeResourceEditor = null;
function resourceText(value, key='') {
  if (value === null || value === undefined) return '';
  if (key === 'Y舱阶梯' && Array.isArray(value)) return value.map(row => Array.isArray(row) ? `${row[0]}-${row[1]}人：¥${row[2]}` : String(row)).join('；');
  if (Array.isArray(value)) return value.map(x => resourceText(x)).join('；');
  if (typeof value === 'object') return Object.entries(value).map(([k,v]) => `${k}：${resourceText(v)}`).join('；');
  return String(value);
}
function appendResourceField(fields, key, path, value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    Object.entries(value).forEach(([child, childValue]) => appendResourceField(fields, `${key}.${child}`, path, childValue));
  } else fields.push({key, path, value});
}
function resourceFields(item) {
  const fields = [];
  appendResourceField(fields, 'id', 'top', item.id);
  Object.entries(item.attrs || {}).forEach(([key, value]) => appendResourceField(fields, key, 'attrs', value));
  Object.entries(item).forEach(([key, value]) => {
    if (key !== 'id' && key !== 'attrs') appendResourceField(fields, key, 'top', value);
  });
  return fields;
}
function resourceTableMarkup(type, rows, fieldSource) {
  const keys = [];
  fieldSource.forEach(item => resourceFields(item).forEach(field => {
    const id = `${field.path}:${field.key}`;
    if (!keys.some(x => x.id === id)) keys.push({id, key:field.key, path:field.path});
  }));
  if (!rows.length) return `<div class="small" style="padding:20px 0">暂无${RESOURCE_TYPES.find(x=>x[0]===type)[1]}数据</div>`;
  const cell = (field, key) => {
    const value = resourceText(field ? field.value : '', key);
    return `<td class="resource-cell" title="${esc(value)}">${value ? esc(value) : '<span class="resource-empty">—</span>'}</td>`;
  };
  return `<div class="table-wrap"><table class="resource-table"><thead><tr>${keys.map(x=>`<th>${esc(RESOURCE_LABELS[x.key] || x.key)}</th>`).join('')}<th class="resource-actions-header">操作</th></tr></thead><tbody>${rows.map(row=>`<tr>${keys.map(x=>cell(resourceFields(row.item).find(f=>f.key===x.key&&f.path===x.path), x.key)).join('')}<td class="resource-actions-cell"><div class="resource-row-actions"><button type="button" class="btn primary" data-resource-edit="${type}" data-resource-index="${row.index}">编辑</button><button type="button" class="btn danger" data-resource-delete="${type}" data-resource-index="${row.index}">删除</button></div></td></tr>`).join('')}</tbody></table></div>`;
}
function getResourceValue(item, path, key) {
  let target = path === 'attrs' ? (item.attrs || {}) : item;
  for (const part of key.split('.')) { if (target === undefined || target === null) return undefined; target = target[part]; }
  return target;
}
function setResourceValue(item, path, key, value) {
  let target = path === 'attrs' ? (item.attrs = item.attrs || {}) : item;
  const parts = key.split('.');
  parts.slice(0,-1).forEach(part => { target[part] = target[part] || {}; target = target[part]; });
  target[parts[parts.length-1]] = value;
}
function resourceTypedValue(original, text, key='') {
  if (key === 'Y舱阶梯' && Array.isArray(original)) {
    const rows = text.split(/[；;]+/).map(part => part.match(/^\s*(\d+)\s*[-~至]\s*(\d+)\s*人?\s*[：:]\s*[¥￥]?([\d.]+)\s*$/)).filter(Boolean);
    return rows.length ? rows.map(row => [Number(row[1]), Number(row[2]), Number(row[3])]) : original;
  }
  if (typeof original === 'number') { const number = Number(text); return Number.isNaN(number) ? original : number; }
  if (typeof original === 'boolean') return ['true','是','1'].includes(text.toLowerCase());
  return text;
}
function applyResourceTableEdits(data) {
  document.querySelectorAll('[data-resource-field]').forEach(input => {
    const item = data.resources[input.dataset.resourceType][Number(input.dataset.resourceIndex)];
    const original = getResourceValue(item, input.dataset.resourcePath, input.dataset.resourceField);
    setResourceValue(item, input.dataset.resourcePath, input.dataset.resourceField, resourceTypedValue(original, input.value, input.dataset.resourceField));
  });
}
function filteredPersonRows(items) {
  const query = ($('#personSearch')?.value || '').trim().toLowerCase();
  return items.map((item,index) => ({item,index})).filter(row => !query || JSON.stringify(row.item).toLowerCase().includes(query));
}
function refreshPersonTable() {
  if (!activeResourceEditor) return;
  const items = activeResourceEditor.data.resources.person || [];
  const rows = filteredPersonRows(items);
  const pageSize = 100;
  const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
  activeResourceEditor.personPage = Math.min(activeResourceEditor.personPage || 1, totalPages);
  const start = (activeResourceEditor.personPage - 1) * pageSize;
  const pageRows = rows.slice(start, start + pageSize);
  $('#personTableWrap').innerHTML = resourceTableMarkup('person', pageRows, items);
  $('#personPageInfo').textContent = `第 ${activeResourceEditor.personPage} / ${totalPages} 页，共 ${rows.length} 人`;
  $('#personPrev').disabled = activeResourceEditor.personPage <= 1;
  $('#personNext').disabled = activeResourceEditor.personPage >= totalPages;
  bindResourceActions();
}
function showResourceTab(type) {
  document.querySelectorAll('[data-resource-panel]').forEach(panel => panel.classList.toggle('hidden', panel.dataset.resourcePanel !== type));
  document.querySelectorAll('[data-resource-tab]').forEach(button => {
    const active = button.dataset.resourceTab === type;
    button.classList.toggle('active', active);
    button.classList.toggle('primary', active);
    button.classList.toggle('muted', !active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
  });
}
function bindResourceActions() {
  document.querySelectorAll('[data-resource-edit]').forEach(button => button.onclick=()=>{
    applyResourceTableEdits(activeResourceEditor.data);
    openResourceEdit(button.dataset.resourceEdit, Number(button.dataset.resourceIndex));
  });
  document.querySelectorAll('[data-resource-delete]').forEach(button => button.onclick=()=>{
    if (!confirm('确定删除这条资源记录吗？')) return;
    const data = activeResourceEditor.data; applyResourceTableEdits(data);
    data.resources[button.dataset.resourceDelete].splice(Number(button.dataset.resourceIndex), 1);
    renderResourcesView(activeResourceEditor.sid, data);
  });
  document.querySelectorAll('[data-resource-add]').forEach(button => button.onclick=()=>{$('#resourceAddModal').dataset.type=button.dataset.resourceAdd;openResourceAdd(button.dataset.resourceAdd);});
}
function openResourceEdit(type, index) {
  const item = activeResourceEditor?.data?.resources?.[type]?.[index];
  if (!item) return;
  const fields = resourceFields(item);
  activeResourceEditor.edit = {type, index, fields};
  $('#resourceEditTitle').textContent = `编辑${RESOURCE_TYPES.find(x=>x[0]===type)?.[1] || '资源'}`;
  $('#resourceEditFields').innerHTML = fields.map((field, fieldIndex) => {
    const original = field.value;
    const inputType = typeof original === 'number' ? 'number' : 'text';
    return `<label class="resource-edit-field">${esc(RESOURCE_LABELS[field.key] || field.key)}<input type="${inputType}" data-edit-index="${fieldIndex}" value="${esc(resourceText(original, field.key))}"></label>`;
  }).join('');
  $('#resourceEditModal').classList.remove('hidden');
}
function closeResourceEdit() {
  $('#resourceEditModal').classList.add('hidden');
  if (activeResourceEditor) activeResourceEditor.edit = null;
}
function confirmResourceEdit() {
  const edit = activeResourceEditor?.edit;
  if (!edit) return;
  const item = activeResourceEditor.data.resources[edit.type]?.[edit.index];
  if (!item) return closeResourceEdit();
  edit.fields.forEach((field, fieldIndex) => {
    const input = $(`[data-edit-index="${fieldIndex}"]`);
    if (!input) return;
    const original = getResourceValue(item, field.path, field.key);
    setResourceValue(item, field.path, field.key, resourceTypedValue(original, input.value.trim(), field.key));
  });
  const sid = activeResourceEditor.sid;
  const data = activeResourceEditor.data;
  closeResourceEdit();
  renderResourcesView(sid, data);
}
function openResourceAdd(type) {
  const label = RESOURCE_TYPES.find(x=>x[0]===type)[1];
  $('#resourceAddTitle').textContent = `新增${label}`;
  $('#resourceAddFields').innerHTML = RESOURCE_ADD_FIELDS[type].map((field,index)=>`<label style="display:block;margin:8px 0;font-size:.85rem">${field[1]}<input type="text" data-add-index="${index}" style="display:block;width:100%;margin-top:3px"></label>`).join('');
  $('#resourceAddModal').classList.remove('hidden');
}
function closeResourceAdd() { $('#resourceAddModal').classList.add('hidden'); }
function confirmResourceAdd() {
  const type = $('#resourceAddModal').dataset.type;
  const item = {attrs:{}};
  RESOURCE_ADD_FIELDS[type].forEach((field,index)=>{
    const value = $(`[data-add-index="${index}"]`).value.trim();
    if (!value) return;
    const original = field[3] === 'number' ? 0 : field[3] === 'boolean' ? false : '';
    setResourceValue(item, field[2], field[0], resourceTypedValue(original, value, field[0]));
  });
  if (!item.id) { alert('请填写编号'); return; }
  applyResourceTableEdits(activeResourceEditor.data);
  activeResourceEditor.data.resources[type].push(item);
  closeResourceAdd();
  renderResourcesView(activeResourceEditor.sid, activeResourceEditor.data);
}
function renderResourcesView(sid, data) {
  activeResourceEditor = {sid, data, personPage:activeResourceEditor?.personPage || 1};
  const resources = data.resources || {};
  const tabs = RESOURCE_TYPES.map(([type,label]) => `<button type="button" class="btn muted" role="tab" aria-selected="false" data-resource-tab="${type}">${label} (${(resources[type]||[]).length})</button>`).join('');
  const panels = RESOURCE_TYPES.map(([type,label],index) => {
    const isPerson = type === 'person';
    const addButton = `<div class="actions resource-add-actions"><button type="button" class="btn" data-resource-add="${type}">新增${label}</button></div>`;
    const controls = isPerson
      ? `<div class="resource-toolbar"><div class="resource-search"><input id="personSearch" type="text" placeholder="搜索人员姓名、城市、职级等" style="min-width:280px"></div>${addButton}</div><div id="personTableWrap"></div><div class="actions resource-pagination"><button type="button" class="btn muted" id="personPrev">上一页</button><span id="personPageInfo" class="small"></span><button type="button" class="btn muted" id="personNext">下一页</button></div>`
      : `${addButton}<div id="${type}TableWrap">${resourceTableMarkup(type,(resources[type]||[]).map((item,index)=>({item,index})),resources[type]||[])}</div>`;
    return `<section data-resource-panel="${type}" class="${index===0?'':'hidden'}">${controls}</section>`;
  }).join('');
  app.innerHTML = `<div class="card"><h2>核对资源</h2><div class="actions resource-tabs" style="margin-top:8px">${tabs}</div>${panels}<form id="resourcesForm"><div class="actions"><button class="btn success">确认并开始分配</button><button type="button" class="btn muted" id="back">返回</button></div></form><div id="resourceAddModal" class="hidden" data-type="person" style="position:fixed;inset:0;background:#0006;z-index:10;padding:8vh 20px"><div class="card" style="max-width:560px;margin:auto;max-height:84vh;overflow:auto"><h3 id="resourceAddTitle">新增资源</h3><div id="resourceAddFields"></div><div class="actions"><button type="button" class="btn success" onclick="confirmResourceAdd()">确认添加</button><button type="button" class="btn muted" onclick="closeResourceAdd()">取消</button></div></div></div><div id="resourceEditModal" class="hidden" style="position:fixed;inset:0;background:#0006;z-index:11;padding:8vh 20px"><div class="card resource-edit-modal"><h3 id="resourceEditTitle">编辑资源</h3><div id="resourceEditFields"></div><div class="actions"><button type="button" class="btn success" onclick="confirmResourceEdit()">保存修改</button><button type="button" class="btn muted" onclick="closeResourceEdit()">取消</button></div></div></div></div>`;
  document.querySelectorAll('[data-resource-tab]').forEach(button=>button.onclick=()=>{applyResourceTableEdits(data);showResourceTab(button.dataset.resourceTab);});
  document.querySelectorAll('[data-resource-add]').forEach(button=>button.onclick=()=>{$('#resourceAddModal').dataset.type=button.dataset.resourceAdd;openResourceAdd(button.dataset.resourceAdd);});
  $('#personSearch').oninput=()=>{applyResourceTableEdits(data);activeResourceEditor.personPage=1;refreshPersonTable();};
  $('#personPrev').onclick=()=>{applyResourceTableEdits(data);activeResourceEditor.personPage--;refreshPersonTable();};
  $('#personNext').onclick=()=>{applyResourceTableEdits(data);activeResourceEditor.personPage++;refreshPersonTable();};
  $('#back').onclick=()=>renderSession(sid);
  $('#resourcesForm').onsubmit=async e=>{e.preventDefault();applyResourceTableEdits(data);try{await api(`/api/session/${encodeURIComponent(sid)}/review/resources`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});renderSession(sid);}catch(err){showError(err);}};
  showResourceTab('person');
  refreshPersonTable(); bindResourceActions();
}
async function renderResources(sid) {
  try { const data=await api(`/api/session/${encodeURIComponent(sid)}/review/resources`); renderResourcesView(sid,data); } catch(err){showError(err);}
}
async function renderResult(sid) {
  try { const data=await api(`/api/session/${encodeURIComponent(sid)}/result`); const r=data.result; app.innerHTML=`<div class="card"><h2>${r.status==='INFEASIBLE'?'未能完成分配':'航班分配结果'}</h2><div class="grid"><div class="stat"><b>${esc(r.num_assigned||0)}</b>已安排人数</div><div class="stat"><b>${esc(r.convenience_score||0)}</b>便利度</div><div class="stat"><b>${r.cost_complete===false?'成本未知':'¥'+esc(r.cost_score||0)}</b>${r.cost_complete===false?'未执行成本优化':'总费用'}</div></div><div class="actions"><button class="btn primary" data-file="solution.csv">下载分配明细</button><button class="btn primary" data-file="stats.csv">下载座位统计</button>${data.can_decide?'<button class="btn muted" id="loop">重新调整</button><button class="btn success" id="finish">完成任务</button>':''}<button class="btn muted" id="home">返回首页</button></div></div>`; document.querySelectorAll('[data-file]').forEach(b=>b.onclick=async()=>{try{const d=await api(`/api/session/${encodeURIComponent(sid)}/download/${b.dataset.file}`);window.location.href=d.url;}catch(err){showError(err);}}); if($('#loop')) $('#loop').onclick=()=>decide(sid,'loop'); if($('#finish')) $('#finish').onclick=()=>decide(sid,'finish'); $('#home').onclick=()=>{location.hash='';renderHome();}; } catch(err){showError(err);}
}
async function decide(sid, action) { try { await api(`/api/session/${encodeURIComponent(sid)}/decide`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action})}); renderSession(sid); } catch(err){showError(err);} }
async function boot() {
  try {
    state.config = await fetch('/app-config.json', {cache:'no-store'}).then(r => r.ok ? r.json() : ({}));
    $('#logout').onclick = logout;
    $('#admin').onclick = renderAdmin;
    if (!authEnabled()) return renderLogin('认证服务尚未配置，请联系系统管理员。');
    if (!state.token) return renderLogin();
    await loadCurrentUser();
  } catch (err) {
    if (err.code === 'account_pending') renderPending();
    else showError(err);
  }
}
boot();
