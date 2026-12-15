document.addEventListener('DOMContentLoaded', () => {
  const form = document.querySelector('#chat-form');
  if (!form) return;

  const input = document.querySelector('#chat-input');
  const messages = document.querySelector('#messages');
  const sendButton = form.querySelector('button[type="submit"]');
  const quickActions = [...document.querySelectorAll('.ai-action')];
  const status = document.querySelector('#ai-status');
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  const REQUEST_TIMEOUT_MS = 28000;
  let pending = false;

  if (!input || !messages || !sendButton || !status) return;

  function addMessage(role, text) {
    const item = document.createElement('div');
    item.className = `message ${role}`;
    item.textContent = text;
    messages.appendChild(item);
    messages.scrollTop = messages.scrollHeight;
    return item;
  }

  function setLoading(isLoading) {
    pending = isLoading;
    input.disabled = isLoading;
    sendButton.disabled = isLoading;
    quickActions.forEach((button) => { button.disabled = isLoading; });
    status.textContent = isLoading ? 'Thinking…' : '';
    status.classList.toggle('loading', isLoading);
  }

  async function ask(message, mode = 'chat') {
    if (pending) return;
    const requestId = globalThis.crypto?.randomUUID?.()
      || `web-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const welcome = document.querySelector('#welcome');
    if (welcome) welcome.remove();
    const userItem = mode === 'chat' ? addMessage('user', message) : null;
    setLoading(true);
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timerId = controller ? setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS) : null;
    try {
      const response = await fetch('/api/ai', {
        method: 'POST',
        credentials: 'same-origin',
        signal: controller?.signal,
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': csrf || '',
          'X-Request-ID': requestId
        },
        body: JSON.stringify({ message, mode })
      });
      const contentType = response.headers.get('content-type') || '';
      const data = contentType.includes('application/json')
        ? await response.json().catch(() => ({}))
        : {};
      if (!response.ok) {
        const detail = typeof data.error === 'string' && data.error.trim()
          ? data.error
          : `The server returned HTTP ${response.status}. Please try again.`;
        const authHint = response.status === 401
          ? ' Please refresh and log in again.'
          : (response.status === 400 && detail.toLowerCase().includes('token')
            ? ' Please refresh the page to renew your session token.'
            : '');
        throw new Error(`${detail}${authHint} (Request ID: ${data.request_id || response.headers.get('X-Request-ID') || requestId})`);
      }
      if (typeof data.answer !== 'string' || !data.answer.trim()) {
        throw new Error(`The server returned an empty AI response. Please try again. (Request ID: ${data.request_id || requestId})`);
      }
      addMessage('assistant', data.answer);
    } catch (error) {
      if (mode === 'chat' && !input.value) {
        input.value = message;
        userItem?.remove();
      }
      if (error.name === 'AbortError') {
        addMessage('assistant', `Request timed out waiting for the server. Please try again. (Request ID: ${requestId})`);
      } else {
        const requestReference = error instanceof TypeError
          ? ` (Request ID: ${requestId}; no readable server response)`
          : '';
        addMessage('assistant', `Could not complete that request: ${error.message}${requestReference}`);
      }
    } finally {
      if (timerId) clearTimeout(timerId);
      setLoading(false);
      input.focus();
    }
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const message = input.value.trim();
    if (!message || pending) return;
    input.value = '';
    ask(message);
  });
  quickActions.forEach((button) => button.addEventListener('click', () => ask('', button.dataset.mode)));
});
