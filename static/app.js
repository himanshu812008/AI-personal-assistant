document.addEventListener('DOMContentLoaded', () => {
  const form = document.querySelector('#chat-form');
  if (!form) return;

  const input = document.querySelector('#chat-input');
  const messages = document.querySelector('#messages');
  const sendButton = form.querySelector('button[type="submit"]');
  const quickActions = [...document.querySelectorAll('.ai-action')];
  const status = document.querySelector('#ai-status');
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  let pending = false;

  function addMessage(role, text) {
    const item = document.createElement('div');
    item.className = `message ${role}`;
    item.textContent = text;
    messages.appendChild(item);
    messages.scrollTop = messages.scrollHeight;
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
    if (mode === 'chat') addMessage('user', message);
    setLoading(true);
    try {
      const response = await fetch('/api/ai', {
        method: 'POST',
        credentials: 'same-origin',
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
        throw new Error(`${detail} (Request ID: ${data.request_id || response.headers.get('X-Request-ID') || requestId})`);
      }
      if (typeof data.answer !== 'string' || !data.answer.trim()) {
        throw new Error(`The server returned an empty AI response. Please try again. (Request ID: ${data.request_id || requestId})`);
      }
      addMessage('assistant', data.answer);
    } catch (error) {
      const requestReference = error instanceof TypeError
        ? ` (Request ID: ${requestId}; no readable server response)`
        : '';
      addMessage('assistant', `Could not complete that request: ${error.message}${requestReference}`);
    } finally {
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
