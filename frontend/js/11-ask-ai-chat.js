function enableChatInput(enabled) {
  const input = document.getElementById("chatInput");
  const btn = document.getElementById("chatSendBtn");
  if (input) input.disabled = !enabled;
  if (btn) btn.disabled = !enabled;
}

function renderChatAnswer(bubble, text) {
  if (typeof renderSummaryMarkup === "function") {
    bubble.innerHTML = renderSummaryMarkup(text);
  } else {
    bubble.textContent = text;
  }
}

function renderChatEmpty() {
  const container = document.getElementById("chatMessages");
  if (!container) return;
  container.innerHTML = "";
  
  const empty = document.createElement("div");
  empty.className = "chat-empty";
  empty.id = "chatEmptyState";
  
  const chatIcon = (typeof ICONS !== 'undefined' && ICONS.chat) ? ICONS.chat : '💬';
  const titleText = (typeof state !== 'undefined' && state.lesson) ? state.lesson.title : "this lesson";
  
  const safeTitle = escapeHtml(String(titleText));
  empty.innerHTML = `<span class="chat-empty__icon">${chatIcon}</span>
    <strong class="chat-empty__title">What would you like to know?</strong>
    <p>Ask about <strong>${safeTitle}</strong>. I’ll use the lesson content to answer.</p>
    <div class="chat-suggestions" aria-label="Suggested questions">
      <button class="chat-suggestion" type="button" data-chat-prompt="Give me a concise summary of this lesson.">Give me a concise summary</button>
      <button class="chat-suggestion" type="button" data-chat-prompt="What are the most important ideas in this lesson?">What are the key ideas?</button>
      <button class="chat-suggestion" type="button" data-chat-prompt="Explain the hardest concept in simple terms.">Explain a concept simply</button>
      <button class="chat-suggestion" type="button" data-chat-prompt="Create a short quiz based on this lesson.">Make me a quick quiz</button>
    </div>`;
  container.appendChild(empty);
}

function appendMessage(role, text) {
  const emptyState = document.getElementById("chatEmptyState");
  if (emptyState) emptyState.remove();

  const wrap = document.createElement("div");
  wrap.className = `message message--${role}`;

  const botIcon = (typeof ICONS !== 'undefined' && ICONS.bot) ? ICONS.bot : '🤖';
  const copyIcon = (typeof ICONS !== 'undefined' && ICONS.copy) ? ICONS.copy : '📋';

  const avatar = role === "user" 
    ? `<span class="message__avatar">You</span>` 
    : `<span class="message__avatar">${botIcon}</span>`;

  const bodyId = `msg-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
  
  wrap.innerHTML = `
    ${avatar}
    <div class="message__body">
      <div class="message__bubble" id="${bodyId}"></div>
      ${role === "ai" ? `<div class="message__actions"><button type="button" class="message__copy-btn" data-target="${bodyId}">${copyIcon} Copy</button></div>` : ""}
    </div>`;
    
  const bubble = wrap.querySelector(`#${bodyId}`);
  if (role === "ai") {
    renderChatAnswer(bubble, text);
  } else {
    bubble.textContent = text;
  }
  
  const chatMessages = document.getElementById("chatMessages");
  chatMessages.appendChild(wrap);
  chatMessages.scrollTo({ top: chatMessages.scrollHeight, behavior: "smooth" });

  // Copy button is only for AI messages
  if (role === "ai") {
    wrap.querySelector(".message__copy-btn").addEventListener("click", async (e) => {
      e.preventDefault();
      if (typeof copyToClipboard === 'function') {
        await copyToClipboard(wrap.querySelector(".message__bubble").innerText);
      }
      if (typeof showToast === 'function') showToast("Answer copied.", "success");
    });
  }

  return wrap;
}

function appendStreamedMessage() {
  const wrap = appendMessage("ai", "");
  const bubble = wrap.querySelector(".message__bubble");
  let pendingText = "";
  let frameId = null;
  let finishResolver = null;

  const renderFrame = () => {
    frameId = null;
    if (pendingText) {
      const characters = Math.min(12, Math.max(1, Math.ceil(pendingText.length / 3)));
      bubble.textContent += pendingText.slice(0, characters);
      pendingText = pendingText.slice(characters);
      const chatMessages = document.getElementById("chatMessages");
      if (chatMessages) chatMessages.scrollTop = chatMessages.scrollHeight;
      frameId = requestAnimationFrame(renderFrame);
    } else if (finishResolver) {
      const resolve = finishResolver;
      finishResolver = null;
      resolve();
    }
  };

  const scheduleRender = () => {
    if (frameId === null) frameId = requestAnimationFrame(renderFrame);
  };

  return {
    append(text) {
      pendingText += text;
      scheduleRender();
    },
    finish() {
      const finishRendering = () => {
        renderChatAnswer(bubble, bubble.textContent);
      };
      if (!pendingText && frameId === null) {
        finishRendering();
        return Promise.resolve();
      }
      return new Promise((resolve) => {
        finishResolver = () => {
          finishRendering();
          resolve();
        };
        scheduleRender();
      });
    },
    get text() {
      return bubble.textContent + pendingText;
    }
  };
}

function showTypingIndicator() {
  const wrap = document.createElement("div");
  wrap.className = "message message--ai";
  wrap.id = "typingIndicatorMsg";
  const botIcon = (typeof ICONS !== 'undefined' && ICONS.bot) ? ICONS.bot : '🤖';
  wrap.innerHTML = `<span class="message__avatar">${botIcon}</span>
    <div class="message__body">
      <div class="typing-indicator"><span></span><span></span><span></span></div>
    </div>`;
  const chatMessages = document.getElementById("chatMessages");
  chatMessages.appendChild(wrap);
  chatMessages.scrollTo({ top: chatMessages.scrollHeight, behavior: "smooth" });
}

function hideTypingIndicator() {
  const el = document.getElementById("typingIndicatorMsg");
  if (el) el.remove();
}

async function sendChatMessage(question) {
  const text = (question || "").trim();
  if (!text || (typeof state !== 'undefined' && (state.chat.busy || !state.lesson))) return;

  appendMessage("user", text);
  if (typeof state !== 'undefined') state.chat.busy = true;
  enableChatInput(false);
  
  const input = document.getElementById("chatInput");
  if (input) input.value = "";
  autoResizeChatInput();
  showTypingIndicator();

  try {
    if (typeof state !== 'undefined' && state.isDemo) {
      await new Promise((r) => setTimeout(r, 650));
      hideTypingIndicator();
      appendMessage("ai", `This is a sample lesson, so I can't generate a real answer to "${text}." Process an actual YouTube video and I'll answer using only that video's transcript.`);
    } else {
      let streamedMessage;
      await callAskAPIStream(text, (chunk) => {
        if (!streamedMessage) {
          hideTypingIndicator();
          streamedMessage = appendStreamedMessage();
        }
        streamedMessage.append(chunk);
      });
      hideTypingIndicator();
      if (!streamedMessage) {
        streamedMessage = appendStreamedMessage();
        streamedMessage.append("I couldn't find anything about that in the lesson transcript.");
      }
      await streamedMessage.finish();
    }
    
    const unreadDot = document.getElementById("chatUnreadDot");
    if (typeof state !== 'undefined' && state.currentView !== "ask-ai" && unreadDot) unreadDot.hidden = false;
  } catch (err) {
    hideTypingIndicator();
    const message = (err && err.friendly) || "The assistant couldn't answer that. Try asking again.";
    const errWrap = appendMessage("error", message);
    errWrap.classList.add("message--error");
  } finally {
    if (typeof state !== 'undefined') state.chat.busy = false;
    enableChatInput(true);
    const focusInput = document.getElementById("chatInput");
    if (focusInput) focusInput.focus();
  }
}

async function callAskAPI(question) {
  if (typeof state === 'undefined' || !state.sessionId) {
    throw { friendly: "Process a video first, then ask questions about it." };
  }
  let response;
  try {
    response = await window.authenticatedFetch(`${state.apiBase}/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.sessionId, question }),
    });
  } catch (networkErr) {
    throw { friendly: "Can't reach the server right now. Check your connection and try again." };
  }
  if (response.status === 401) {
    throw { friendly: "Please log in to ask questions about a lesson." };
  }
  if (response.status === 404) {
    throw { friendly: "This lesson's session has expired on the server. Process the video again." };
  }
  if (!response.ok) {
    throw { friendly: "The assistant couldn't answer that. Try asking again." };
  }
  let data;
  try {
    data = await response.json();
  } catch (e) {
    throw { friendly: "The assistant sent back something unexpected. Try asking again." };
  }
  return data.answer;
}

async function callAskAPIStream(question, onChunk) {
  if (typeof state === 'undefined' || !state.sessionId) {
    throw { friendly: "Process a video first, then ask questions about it." };
  }

  let response;
  try {
    response = await window.authenticatedFetch(`${state.apiBase}/ask/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.sessionId, question }),
    });
  } catch (networkErr) {
    throw { friendly: "Can't reach the server right now. Check your connection and try again." };
  }
  if (response.status === 401) {
    throw { friendly: "Please log in to ask questions about a lesson." };
  }
  if (response.status === 404) {
    throw { friendly: "This lesson's session has expired on the server. Process the video again." };
  }
  if (!response.ok || !response.body) {
    throw { friendly: "The assistant couldn't answer that. Try asking again." };
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let completed = false;

  const processEvent = (eventText) => {
    let eventName = "message";
    let dataText = "";
    eventText.split(/\r?\n/).forEach((line) => {
      if (line.startsWith("event:")) eventName = line.slice(6).trim();
      if (line.startsWith("data:")) dataText += line.slice(5).trim();
    });
    if (eventName === "done") {
      completed = true;
      return;
    }
    if (eventName === "error") {
      let payload = {};
      try { payload = JSON.parse(dataText); } catch (e) {}
      throw { friendly: payload.message || "The assistant couldn't answer that. Try asking again." };
    }
    if (dataText) {
      try {
        const payload = JSON.parse(dataText);
        if (payload.chunk) onChunk(payload.chunk);
      } catch (e) {
        throw { friendly: "The assistant sent back something unexpected. Try asking again." };
      }
    }
  };

  while (!completed) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
    let separator;
    while ((separator = buffer.search(/\r?\n\r?\n/)) !== -1) {
      const eventText = buffer.slice(0, separator);
      const separatorLength = buffer.slice(separator).startsWith("\r\n\r\n") ? 4 : 2;
      buffer = buffer.slice(separator + separatorLength);
      processEvent(eventText);
    }
    if (done) break;
  }
  if (buffer.trim()) processEvent(buffer);
}

function autoResizeChatInput() {
  const el = document.getElementById("chatInput");
  if (!el) return;
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 140) + "px";
}

function clearChatView() {
  state.chat.messages = [];
  renderChatEmpty();
}

function clearLessonChat() {
  if (typeof state !== "undefined" && state.chat.busy) return;
  if (!window.confirm("Clear the chat from this page? Saved chat history will remain.")) return;

  clearChatView();
  if (typeof showToast === "function") {
    showToast("Chat cleared from this page. Saved history remains.", "info");
  }
}

async function deleteLessonChat() {
  if (typeof state !== "undefined" && state.chat.busy) return;
  if (!window.confirm("Delete this lesson's saved chat history? This cannot be undone.")) return;

  const button = document.getElementById("deleteChatBtn");
  if (button) button.disabled = true;
  const hasSavedChat = state.sessionId && !state.isDemo;
  try {
    if (hasSavedChat) {
      const response = await window.authenticatedFetch(
        `${state.apiBase}/lesson/${encodeURIComponent(state.sessionId)}/chat`,
        { method: "DELETE" }
      );
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(data.detail || "Could not delete this lesson's chat history.");
      }
    }

    clearChatView();
    if (typeof showToast === "function") {
      showToast(hasSavedChat ? "Chat history deleted." : "Chat cleared from this page.", "info");
    }
  } catch (error) {
    if (typeof showToast === "function") {
      showToast(error.message || "Could not delete this lesson's chat history.", "error");
    }
  } finally {
    if (button) button.disabled = false;
  }
}

function initChat() {
  document.addEventListener("submit", (e) => {
    if (e.target && e.target.id === "chatForm") {
      e.preventDefault();
      const input = document.getElementById("chatInput");
      if (input) sendChatMessage(input.value);
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.target && e.target.id === "chatInput") {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendChatMessage(e.target.value);
      }
    }
  });

  document.addEventListener("input", (e) => {
    if (e.target && e.target.id === "chatInput") {
      autoResizeChatInput();
    }
  });

  document.addEventListener("click", (e) => {
    const promptButton = e.target.closest("[data-chat-prompt]");
    if (promptButton) {
      sendChatMessage(promptButton.dataset.chatPrompt);
      return;
    }

    // 1. Clear Chat Button
    if (e.target.closest("#clearChatBtn")) {
      clearLessonChat();
      return;
    }

    if (e.target.closest("#deleteChatBtn")) {
      deleteLessonChat();
      return;
    }

    // 2. Question Item Click (Event Delegation)
    const qBtn = e.target.closest(".question-item");
    if (qBtn) {
      e.preventDefault();
      if (typeof window.setActiveView === 'function') {
        window.setActiveView("ask-ai");
      }
      
      const idx = qBtn.dataset.index;
      if (typeof state !== 'undefined' && state.lesson && state.lesson.questions) {
        const questionText = state.lesson.questions[idx];
        if (questionText) {
          setTimeout(() => {
            sendChatMessage(questionText);
          }, 150);
        }
      }
    }
  });
}

// Global Exports
window.enableChatInput = enableChatInput;
window.renderChatEmpty = renderChatEmpty;
window.appendMessage = appendMessage;
window.sendChatMessage = sendChatMessage;
window.initChat = initChat;
