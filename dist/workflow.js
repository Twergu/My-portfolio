/* IT-support workflow: human confirmation before any external write.
   The Agent only proposes a draft; this card is where a person edits,
   cancels, or confirms it. Nothing reaches GitHub without that click. */
'use strict';

function workflowStatusText(draft) {
  const t = (zh, ja) => state.locale === 'ja' ? ja : zh;
  if (draft.status === 'submitted') return t('已创建 GitHub Issue', 'GitHub Issue を作成済み');
  if (draft.status === 'cancelled') return t('草稿已取消，未创建 Issue', '下書きをキャンセルしました（Issue 未作成）');
  if (draft.status === 'failed') return t(`提交失败，草稿已保留（${draft.error_code || 'error'}）`, `送信に失敗しました。下書きは保持されています（${draft.error_code || 'error'}）`);
  if (draft.status === 'submitting') return t('正在提交…', '送信中…');
  return t('草稿 · 尚未提交', '下書き · 未送信');
}

function workflowDraftHTML(message) {
  const draft = message.workflow_draft;
  if (!draft) return '';
  const t = (zh, ja) => state.locale === 'ja' ? ja : zh;
  const editable = draft.status === 'draft';
  const confirmable = ['draft', 'failed'].includes(draft.status);
  const link = draft.github_url ? `<a class="text-button" href="${esc(draft.github_url)}" target="_blank" rel="noopener">${t('打开 Issue', 'Issue を開く')} #${esc(draft.github_issue_number)}</a>` : '';
  const webhook = draft.webhook_status && draft.webhook_status !== 'not_configured'
    ? `<small>${t('通知', '通知')}: ${esc(draft.webhook_status)}</small>` : '';
  return `<section class="workflow-draft" data-workflow-draft="${esc(draft.id)}">
    <div class="workflow-draft-head"><strong>${t('IT 支持 Issue 草稿', 'ITサポート Issue 下書き')}</strong><span>${esc(workflowStatusText(draft))}</span>${webhook}</div>
    <label>${t('标题', 'タイトル')}<input data-workflow-title value="${esc(draft.title)}" ${editable ? '' : 'disabled'}></label>
    <label>${t('内容', '本文')}<textarea data-workflow-body rows="7" ${editable ? '' : 'disabled'}>${esc(draft.body)}</textarea></label>
    <div class="workflow-draft-actions">${link}
      ${editable ? `<button type="button" class="button secondary compact" data-workflow-action="save">${t('保存修改', '変更を保存')}</button>` : ''}
      ${confirmable ? `<button type="button" class="button secondary compact" data-workflow-action="cancel">${t('取消草稿', 'キャンセル')}</button><button type="button" class="button primary compact" data-workflow-action="confirm">${t('确认并创建 Issue', '確認して Issue を作成')}</button>` : ''}
    </div>
    <p class="rail-note">${t('确认前不会写入 GitHub。请勿在内容中填写密码或令牌。', '確認するまで GitHub には書き込みません。パスワードやトークンは入力しないでください。')}</p>
  </section>`;
}

async function workflowAction(action, card) {
  const id = card.dataset.workflowDraft;
  const message = state.messages.find(m => m.workflow_draft?.id === id);
  if (!message) return;
  const draft = message.workflow_draft;
  const path = `/workflow/drafts/${encodeURIComponent(id)}`;
  try {
    if (action === 'save') {
      message.workflow_draft = await api(path, {method: 'PUT', body: {
        title: card.querySelector('[data-workflow-title]').value,
        body: card.querySelector('[data-workflow-body]').value,
        expected_version: draft.version}});
    } else if (action === 'confirm') {
      message.workflow_draft = await api(`${path}/confirm`, {method: 'POST', body: {expected_version: draft.version}});
    } else if (action === 'cancel') {
      message.workflow_draft = await api(`${path}/cancel`, {method: 'POST'});
    }
  } catch (error) {
    toast(error.message, true);
    message.workflow_draft = await api(path).catch(() => draft);
  }
  renderChat();
}

if (typeof document !== 'undefined' && document.addEventListener) {
  document.addEventListener('click', event => {
    const button = event.target.closest?.('[data-workflow-action]');
    if (button) workflowAction(button.dataset.workflowAction, button.closest('[data-workflow-draft]'));
  });
}
