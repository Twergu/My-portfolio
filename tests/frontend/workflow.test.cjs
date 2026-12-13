'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../../dist/workflow.js'), 'utf8');
function fixture() {
  const requests = [];
  const state = {locale: 'ja', messages: []};
  const context = vm.createContext({
    state,
    esc: value => String(value ?? '').replace(/[&<>\"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch])),
    api: async (path, options) => { requests.push({path, ...options}); return {id: 'd1', status: 'submitted', version: 2, title: 'VPN', body: 'x', github_issue_number: 7, github_url: 'https://github.com/x/y/issues/7', webhook_status: 'not_configured'}; },
    toast: () => {}, renderChat: () => {},
  });
  vm.runInContext(source, context);
  return {context, state, requests};
}

test('draft card is editable, escaped, and says nothing is submitted yet', () => {
  const {context} = fixture();
  const html = context.workflowDraftHTML({workflow_draft: {id: 'd1', status: 'draft', version: 1, title: '<VPN>', body: '接続できない', webhook_status: 'not_configured'}});
  assert.match(html, /未送信/);
  assert.match(html, /&lt;VPN&gt;/);
  assert.match(html, /data-workflow-action="confirm"/);
  assert.equal(context.workflowDraftHTML({}), '');
});

test('confirm sends the reviewed version and shows the issue link', async () => {
  const {context, state, requests} = fixture();
  state.messages.push({workflow_draft: {id: 'd1', status: 'draft', version: 2, title: 'VPN', body: 'x'}});
  await context.workflowAction('confirm', {dataset: {workflowDraft: 'd1'}});
  assert.equal(requests[0].path, '/workflow/drafts/d1/confirm');
  assert.equal(requests[0].body.expected_version, 2);
  assert.match(context.workflowDraftHTML(state.messages[0]), /issues\/7/);
});
