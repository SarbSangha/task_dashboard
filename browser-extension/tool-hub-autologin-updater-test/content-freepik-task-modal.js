// content-freepik-task-modal.js — Task Selection Modal.
//
// Renders inside a Shadow DOM root - a deliberate departure from the plain
// <div> status badges elsewhere in this extension (ensureStatusBadge() /
// ensureFreepikCaptureStatusBadge() in content-freepik.js): those are
// non-interactive readouts where a little CSS bleed-through from Freepik's
// own stylesheet is harmless, but this is a real interactive form blocking a
// real action, so isolation from the host page's CSS matters.
//
// Shows two INDEPENDENT pickers - Task (content-freepik-task-api.js's
// fetchMyActiveFreepikTasks) and Client (fetchActiveFreepikClients, an
// admin-curated global list, unrelated to the Task system) - each its own
// section with its own loading/error/empty state, since one can fail or be
// empty while the other succeeds. Continue requires Client to be selected;
// Task selection is optional.
//
// Exposes exactly one function, openFreepikTaskSelectionModal(), returning a
// Promise that resolves to { taskId, taskName, clientId, clientName } (either
// pair may be null) on Continue, or null on Cancel/ESC/nothing available.
// content-freepik.js's click interceptor is the only caller.

const FREEPIK_TASK_MODAL_HOST_ID = 'rmw-freepik-task-gate-host';
const FREEPIK_PICKER_SEARCH_THRESHOLD = 10;

let freepikTaskModalOpenPromise = null;

// anchorElement: the gated Generate/Download control, used to mount the
// picker inside whatever page dialog contains it (see mountFreepikTaskModal).
function openFreepikTaskSelectionModal(anchorElement = null) {
  // Guards "double-click Generate while the modal is already open" and
  // "popup opened twice" - both collapse to the one in-flight picker.
  if (freepikTaskModalOpenPromise) return freepikTaskModalOpenPromise;

  freepikTaskModalOpenPromise = new Promise((resolve) => {
    mountFreepikTaskModal(resolve, anchorElement);
  }).finally(() => {
    freepikTaskModalOpenPromise = null;
  });

  return freepikTaskModalOpenPromise;
}

function freepikTaskModalStyles() {
  return `
    :host { all: initial; }
    .rmw-overlay {
      position: fixed;
      inset: 0;
      z-index: 2147483647;
      background: rgba(8, 10, 16, 0.6);
      display: flex;
      align-items: center;
      justify-content: center;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    .rmw-dialog {
      width: min(460px, calc(100vw - 32px));
      max-height: min(640px, calc(100vh - 64px));
      display: flex;
      flex-direction: column;
      background: #14161f;
      color: #f1f3f9;
      border-radius: 16px;
      border: 1px solid rgba(255, 255, 255, 0.08);
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.5);
      overflow: hidden;
    }
    .rmw-header {
      padding: 18px 20px 12px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    }
    .rmw-title {
      font-size: 16px;
      font-weight: 600;
      margin: 0 0 4px;
    }
    .rmw-subtitle {
      font-size: 12.5px;
      color: #9aa0b4;
      margin: 0;
    }
    .rmw-body {
      flex: 1;
      overflow-y: auto;
      padding: 4px 20px 12px;
    }
    .rmw-section { margin-top: 14px; }
    .rmw-section-title {
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      color: #9aa0b4;
      margin: 0 0 8px;
    }
    .rmw-search {
      width: 100%;
      box-sizing: border-box;
      margin-bottom: 8px;
      padding: 8px 11px;
      border-radius: 10px;
      border: 1px solid rgba(255, 255, 255, 0.12);
      background: #1b1e29;
      color: #f1f3f9;
      font-size: 13px;
      outline: none;
    }
    .rmw-search:focus { border-color: #6d8bff; }
    .rmw-list { max-height: 176px; overflow-y: auto; }
    .rmw-option {
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 9px 11px;
      border-radius: 10px;
      cursor: pointer;
      margin-bottom: 5px;
      border: 1px solid transparent;
    }
    .rmw-option:hover { background: rgba(255, 255, 255, 0.05); }
    .rmw-option.rmw-selected {
      background: rgba(109, 139, 255, 0.12);
      border-color: rgba(109, 139, 255, 0.5);
    }
    .rmw-option input { margin-top: 3px; accent-color: #6d8bff; }
    .rmw-option-body { flex: 1; min-width: 0; }
    .rmw-option-title {
      font-size: 13.5px;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .rmw-option-meta {
      font-size: 11.5px;
      color: #9aa0b4;
      margin-top: 2px;
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .rmw-badge {
      display: inline-block;
      padding: 1px 7px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.08);
    }
    .rmw-state {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 8px;
      padding: 16px 12px;
      text-align: center;
      color: #c7cbdc;
      font-size: 13px;
    }
    .rmw-spinner {
      width: 18px;
      height: 18px;
      border-radius: 50%;
      border: 2.5px solid rgba(255, 255, 255, 0.18);
      border-top-color: #6d8bff;
      animation: rmw-spin 0.8s linear infinite;
    }
    @keyframes rmw-spin { to { transform: rotate(360deg); } }
    .rmw-validation {
      margin: 0 20px;
      padding: 8px 12px;
      border-radius: 8px;
      background: rgba(255, 99, 99, 0.12);
      border: 1px solid rgba(255, 99, 99, 0.35);
      color: #ffb3b3;
      font-size: 12.5px;
      display: none;
    }
    .rmw-validation.rmw-visible { display: block; }
    .rmw-footer {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      padding: 14px 20px;
      border-top: 1px solid rgba(255, 255, 255, 0.06);
    }
    button.rmw-btn {
      font: inherit;
      font-size: 13px;
      font-weight: 600;
      padding: 9px 16px;
      border-radius: 10px;
      border: 1px solid transparent;
      cursor: pointer;
    }
    .rmw-btn-cancel {
      background: transparent;
      border-color: rgba(255, 255, 255, 0.16);
      color: #e4e6f1;
    }
    .rmw-btn-cancel:hover { background: rgba(255, 255, 255, 0.06); }
    .rmw-btn-continue {
      background: #6d8bff;
      color: #0b0d14;
    }
    .rmw-btn-continue:hover { background: #85a0ff; }
    .rmw-btn-continue:disabled {
      background: rgba(109, 139, 255, 0.25);
      color: rgba(255, 255, 255, 0.4);
      cursor: not-allowed;
    }
  `;
}

function freepikStatusLabel(status) {
  const map = {
    pending: 'Pending', forwarded: 'Forwarded', assigned: 'Assigned',
    in_progress: 'In Progress', need_improvement: 'Needs Improvement',
  };
  return map[status] || (status ? status.replace(/_/g, ' ') : 'Unknown');
}

function escapeFreepikTaskHtml(value) {
  return `${value}`.replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

// One independent picker section (Task or Client) - identical shape for
// both, parameterized so the loading/error/empty/search/select logic isn't
// duplicated between them.
function createFreepikPickerSection(container, { key, title, radioGroupName, fetchItems, metaFor, onSelectionChange }) {
  const section = document.createElement('div');
  section.className = 'rmw-section';
  section.innerHTML = `
    <p class="rmw-section-title">${escapeFreepikTaskHtml(title)}</p>
    <input class="rmw-search" type="text" placeholder="Search…" style="display:none" aria-label="Search ${escapeFreepikTaskHtml(title)}" />
    <div class="rmw-list"><div class="rmw-state"><div class="rmw-spinner"></div><span>Loading…</span></div></div>
  `;
  container.appendChild(section);

  const searchEl = section.querySelector('.rmw-search');
  const listEl = section.querySelector('.rmw-list');
  const state = { items: [], selected: null, closed: false };
  // Only the Client picker keeps a Recent group (content-recent-clients.js).
  const recentClients = key === 'client' ? globalThis.rmwRecentClients : null;

  function setSelected(item) {
    state.selected = item;
    onSelectionChange();
    listEl.querySelectorAll('.rmw-option').forEach((node) => {
      node.classList.toggle('rmw-selected', node.dataset.itemId === String(item?.id));
    });
  }

  function renderOptions(filterText) {
    const q = (filterText || '').trim().toLowerCase();
    const visible = q
      ? state.items.filter((item) => `${item.name || item.title || ''}`.toLowerCase().includes(q))
      : state.items;

    listEl.innerHTML = '';
    if (!visible.length) {
      listEl.innerHTML = '<div class="rmw-state">No matches.</div>';
      return;
    }

    const ordered = recentClients ? recentClients.arrange(visible, Boolean(q)) : visible;
    ordered.forEach((item) => {
      const headingLabel = recentClients?.headingLabel(item);
      if (headingLabel) {
        listEl.appendChild(recentClients.heading(headingLabel));
        return;
      }
      const option = document.createElement('label');
      option.className = 'rmw-option';
      option.dataset.itemId = String(item.id);

      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = radioGroupName;
      radio.value = String(item.id);
      radio.checked = state.selected?.id === item.id;
      radio.addEventListener('change', () => setSelected(item));

      const body = document.createElement('div');
      body.className = 'rmw-option-body';
      const titleEl = document.createElement('div');
      titleEl.className = 'rmw-option-title';
      titleEl.textContent = item.title || item.name || `#${item.id}`;
      const meta = document.createElement('div');
      meta.className = 'rmw-option-meta';
      const parts = metaFor(item);
      meta.innerHTML = parts.map((part) => `<span class="rmw-badge">${escapeFreepikTaskHtml(part)}</span>`).join('');

      body.appendChild(titleEl);
      if (parts.length) body.appendChild(meta);
      option.appendChild(radio);
      option.appendChild(body);
      option.addEventListener('click', (event) => {
        if (event.target !== radio) {
          radio.checked = true;
          setSelected(item);
        }
      });
      listEl.appendChild(option);
    });
  }

  function renderError(message) {
    listEl.innerHTML = '';
    const wrap = document.createElement('div');
    wrap.className = 'rmw-state';
    const text = document.createElement('span');
    text.textContent = message || `Unable to load ${title.toLowerCase()}.`;
    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.className = 'rmw-btn rmw-btn-cancel';
    retryBtn.textContent = 'Retry';
    retryBtn.addEventListener('click', load);
    wrap.appendChild(text);
    wrap.appendChild(retryBtn);
    listEl.appendChild(wrap);
  }

  function renderEmpty(message) {
    listEl.innerHTML = '';
    const wrap = document.createElement('div');
    wrap.className = 'rmw-state';
    wrap.textContent = message;
    listEl.appendChild(wrap);
  }

  async function load() {
    listEl.innerHTML = '<div class="rmw-state"><div class="rmw-spinner"></div><span>Loading…</span></div>';
    // fetchItems() is meant to never reject - it normalizes every failure
    // into { ok: false, error } - but this try/catch is the backstop against
    // any future/unforeseen throw slipping through: without it, an unhandled
    // rejection here leaves the spinner above stuck on "Loading…" forever
    // with no Retry affordance, since nothing else in this call chain has a
    // .catch either.
    let result;
    try {
      result = await fetchItems();
    } catch (error) {
      if (state.closed) return;
      renderError(error?.message || `Unable to load ${title.toLowerCase()}.`);
      return;
    }
    if (state.closed) return;

    if (!result?.ok) {
      renderError(result?.error);
      return;
    }

    state.items = Array.isArray(result.items) ? result.items : [];
    if (!state.items.length) {
      renderEmpty(result.emptyMessage || 'None available.');
      return;
    }

    searchEl.style.display = state.items.length > FREEPIK_PICKER_SEARCH_THRESHOLD ? 'block' : 'none';
    renderOptions(searchEl.value);
  }

  searchEl.addEventListener('input', () => renderOptions(searchEl.value));

  return {
    key,
    load,
    getFirstFocusable: () => (searchEl.style.display === 'block' ? searchEl : listEl.querySelector('.rmw-option input')),
    getSelected: () => state.selected,
    destroy: () => { state.closed = true; },
  };
}

// Magnific's image Edit view is a modal dialog (reka-ui) that dismisses
// itself on any pointer-down or focus OUTSIDE its own DOM subtree. Reported
// 2026-10-19: type an edit prompt, press Generate, pick a client in this
// picker -> the Edit view closed back to /app/tools/image, taking the gated
// Generate button with it, so the replayed click had nothing to land on and
// no edit was generated. Mounting the picker inside that dialog makes every
// interaction with it count as "inside", so the Edit view stays open.
//
// The Edit view is NOT marked role="dialog" (a 0.1.71 field test still
// closed): it is a route-level overlay (/app/creation/<id>) whose "clicked
// outside" check looks at whether the event path contains its white panel,
// in a window capture listener that runs before anything here can stop the
// event. So the picker has to live inside that panel: when the anchor sits
// in a fixed-position layer, use its largest ancestor that does not cover the
// whole viewport (the panel, not the full-screen backdrop around it).
const FREEPIK_MODAL_MIN_PARENT_WIDTH = 480;
const FREEPIK_MODAL_MIN_PARENT_HEIGHT = 420;

function isInsideFixedLayer(element) {
  let current = element;
  while (current && current !== document.body && current !== document.documentElement) {
    try {
      if (getComputedStyle(current).position === 'fixed') return true;
    } catch {}
    current = current.parentElement;
  }
  return false;
}

function findFreepikModalMountParent(anchorElement) {
  const fallback = document.body || document.documentElement;
  if (!anchorElement?.isConnected) return fallback;
  const pageDialog = anchorElement.closest?.('[role="dialog"], [role="alertdialog"], dialog[open]');
  if (pageDialog) return pageDialog;
  if (!isInsideFixedLayer(anchorElement)) return fallback;

  const viewportWidth = window.innerWidth;
  const viewportHeight = window.innerHeight;
  let panel = null;
  let current = anchorElement.parentElement;
  while (current && current !== document.body && current !== document.documentElement) {
    const rect = current.getBoundingClientRect();
    if (rect.width >= viewportWidth * 0.98 && rect.height >= viewportHeight * 0.98) break;
    panel = current;
    current = current.parentElement;
  }
  if (!panel) return fallback;
  const panelRect = panel.getBoundingClientRect();
  if (panelRect.width < FREEPIK_MODAL_MIN_PARENT_WIDTH || panelRect.height < FREEPIK_MODAL_MIN_PARENT_HEIGHT) {
    return fallback;
  }
  return panel;
}

function mountFreepikTaskModal(resolve, anchorElement = null) {
  document.getElementById(FREEPIK_TASK_MODAL_HOST_ID)?.remove();

  const host = document.createElement('div');
  host.id = FREEPIK_TASK_MODAL_HOST_ID;
  const shadow = host.attachShadow({ mode: 'closed' });  // round 11 (SEC-R11-E-05): the tool page can't read the task / client list through host.shadowRoot

  const style = document.createElement('style');
  style.textContent = freepikTaskModalStyles();
  shadow.appendChild(style);

  const overlay = document.createElement('div');
  overlay.className = 'rmw-overlay';
  overlay.setAttribute('role', 'presentation');

  const dialog = document.createElement('div');
  dialog.className = 'rmw-dialog';
  dialog.setAttribute('role', 'dialog');
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-labelledby', 'rmw-task-modal-title');
  overlay.appendChild(dialog);

  dialog.innerHTML = `
    <div class="rmw-header">
      <p class="rmw-title" id="rmw-task-modal-title">Select Task</p>
      <p class="rmw-subtitle">Every generation must be linked to a client. Selecting a task is optional.</p>
    </div>
    <div class="rmw-body"></div>
    <div class="rmw-validation" role="alert"></div>
    <div class="rmw-footer">
      <button type="button" class="rmw-btn rmw-btn-cancel">Cancel</button>
      <button type="button" class="rmw-btn rmw-btn-continue" disabled>Continue</button>
    </div>
  `;

  shadow.appendChild(overlay);
  const mountParent = findFreepikModalMountParent(anchorElement);
  mountParent.appendChild(host);
  console.debug('[RMW Freepik] task picker mounted in', mountParent === document.body
    ? 'document.body'
    : `${mountParent.tagName.toLowerCase()}.${`${mountParent.className || ''}`.trim().split(/\s+/).slice(0, 3).join('.')}`);

  const bodyEl = shadow.querySelector('.rmw-body');
  const validationEl = shadow.querySelector('.rmw-validation');
  const cancelBtn = shadow.querySelector('.rmw-btn-cancel');
  const continueBtn = shadow.querySelector('.rmw-btn-continue');

  let closed = false;

  function close(outcome) {
    if (closed) return;
    closed = true;
    document.removeEventListener('keydown', onKeyDown, true);
    taskSection.destroy();
    clientSection.destroy();
    host.remove();
    resolve(outcome);
  }

  function showValidation(message) {
    validationEl.textContent = message;
    validationEl.classList.toggle('rmw-visible', Boolean(message));
  }

  function updateContinueState() {
    const enabled = Boolean(clientSection.getSelected());
    continueBtn.disabled = !enabled;
    if (enabled) showValidation('');
  }

  function confirmAndClose() {
    const task = taskSection.getSelected();
    const client = clientSection.getSelected();
    if (!client) {
      showValidation('Please select a client before generating.');
      return;
    }
    close({
      taskId: task?.id ?? null,
      taskName: task?.title ?? null,
      clientId: client?.id ?? null,
      clientName: client?.name ?? null,
    });
  }

  const taskSection = createFreepikPickerSection(bodyEl, {
    key: 'task',
    title: 'Select Task',
    radioGroupName: 'rmw-freepik-task-choice',
    onSelectionChange: updateContinueState,
    metaFor: (task) => {
      const parts = [freepikStatusLabel(task.status)];
      if (task.priority) parts.push(task.priority.charAt(0).toUpperCase() + task.priority.slice(1));
      if (task.department) parts.push(task.department);
      return parts;
    },
    fetchItems: async () => {
      const result = await fetchMyActiveFreepikTasks();
      if (!result?.ok) return { ok: false, error: result?.error || 'Unable to load your tasks.' };
      return {
        ok: true,
        items: result.tasks,
        emptyMessage: 'No active tasks found. Please contact your manager or create a task before generating.',
      };
    },
  });

  const clientSection = createFreepikPickerSection(bodyEl, {
    key: 'client',
    title: 'Select Client',
    radioGroupName: 'rmw-freepik-client-choice',
    onSelectionChange: updateContinueState,
    metaFor: () => [],
    fetchItems: async () => {
      const result = await fetchActiveFreepikClients();
      if (!result?.ok) return { ok: false, error: result?.error || 'Unable to load clients.' };
      return {
        ok: true,
        items: result.clients,
        emptyMessage: 'No clients have been added yet.',
      };
    },
  });

  function onKeyDown(event) {
    // Stopped here (document capture) so the page never also sees them:
    // Escape would close the page's own dialog underneath, Enter would
    // submit its prompt.
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close(null);
      return;
    }
    if (event.key === 'Enter' && !continueBtn.disabled) {
      event.preventDefault();
      event.stopPropagation();
      confirmAndClose();
      return;
    }
    if (event.key === 'Tab') {
      // Minimal focus trap: cycle within the dialog's focusable elements.
      const focusable = Array.from(shadow.querySelectorAll('input, button'))
        .filter((node) => !node.disabled && node.offsetParent !== null);
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = shadow.activeElement;
      if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    }
  }

  cancelBtn.addEventListener('click', () => close(null));
  continueBtn.addEventListener('click', confirmAndClose);
  overlay.addEventListener('mousedown', (event) => {
    if (event.target === overlay) close(null);
  });

  // Reported bug: picking a client would silently drop the user back one
  // step - from the asset detail/lightbox view to the search results page
  // underneath it, with this modal still open on top. This dialog renders
  // in a Shadow DOM appended straight onto document.body, structurally
  // separate from Magnific's own lightbox markup - a click event still
  // bubbles out through the shadow boundary to document (retargeted to
  // `host`, an element the lightbox's own DOM subtree does not contain).
  // Magnific/Freepik's lightbox almost certainly closes itself on exactly
  // that pattern - a document-level "did this click land outside the
  // lightbox" listener, the same kind of dismiss-on-outside-interaction
  // behavior already confirmed to close the Download format dropdown
  // earlier (see content-freepik.js's own multi-event gate comments) - so
  // every click inside this modal, not just ones on the empty backdrop,
  // was leaking through and telling the page to close its lightbox. This
  // modal is a full-screen overlay covering the whole page while open, so
  // the underlying page has no legitimate reason to see any of these
  // events at all.
  // focusin/focusout and keys too: a dialog's "focus moved outside me" and
  // Escape handlers dismiss it just like an outside click does.
  [
    'click', 'mousedown', 'mouseup', 'pointerdown', 'pointerup',
    'touchstart', 'touchend', 'focusin', 'focusout', 'keydown', 'keyup',
  ].forEach((type) => {
    overlay.addEventListener(type, (event) => event.stopPropagation());
  });

  document.addEventListener('keydown', onKeyDown, true);
  Promise.all([taskSection.load(), clientSection.load()]).then(() => {
    if (closed) return;
    (taskSection.getFirstFocusable() || clientSection.getFirstFocusable())?.focus();
  });
}
