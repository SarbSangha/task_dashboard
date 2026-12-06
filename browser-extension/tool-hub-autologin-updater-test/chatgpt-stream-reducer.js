// chatgpt-stream-reducer.js
//
// Pure, dependency-free reconstruction of a ChatGPT conversation-send SSE
// stream (POST /backend-api/f/conversation) into the messages it builds, plus
// the helpers that turn the finished assistant message into readable text.
//
// Loaded in THREE places from this one file, so live capture and offline
// tools can never drift apart again:
//   - MAIN world, before content-chatgpt-network.js (manifest.json)
//   - isolated world, before content-chatgpt.js (manifest.json)
//   - Node: protocol-replay-engine.js and tests/chatgpt_stream_reducer_smoke.js
//
// Wire format (verified live against chatgpt.com, 2026-11-19, gpt-6-thinking;
// stream starts with `event: delta_encoding` / `data: "v1"`):
//   - Every delta frame is {p, o, v} (JSON-Pointer path, operation, value),
//     BUT p and o are STICKY: a frame that omits them reuses the previous
//     frame's p / o. So the stream is full of frames like:
//       {v: {message: {...}}}      -> inherits p:"" o:"add"  = a NEW message
//       {v: [{p,o,v}, ...]}        -> inherits o:"patch"     = a batch of ops
//       {v: " more text"}          -> inherits p/o of the last single op
//     The previous parser required explicit p/o, silently dropped all of
//     these, and so lost most of every reply (heading words, the whole
//     "copyable prompt" block) and latched onto the wrong message id.
//   - One turn streams SEVERAL messages: hidden system/context messages, a
//     reasoning_recap ("Worked for 5s"), then the visible answer (channel
//     "final"). The answer arrives with metadata.is_visually_hidden_from_
//     conversation:true and status in_progress; the first patch removes the
//     hidden flag.
//   - Typed frames ({type: "resume_conversation_token" | "input_message" |
//     "message_marker" | "title_generation" | "server_ste_metadata" |
//     "message_stream_complete" | "conversation_detail_metadata"}) are
//     metadata, never patches - and they do NOT touch the sticky p/o state.
//   - Replies that use ChatGPT's UI components (copyable "writing blocks",
//     cards with Copy buttons) carry UI markup in content.parts
//     (<WritingBlock ...>, <box>, <button onClick={() => GenUI.copy(...)}>),
//     and a clean markdown rendering of the same reply in
//     metadata.model_dil_v2.fallbackMarkdown. toDisplayMarkdown() prefers that.
(function installChatGptStreamReducer(root) {
  const DEFAULT_TEXT_POINTER = '/message/content/parts/0';
  const VISIBLE_CONTENT_TYPES = new Set(['text', 'multimodal_text']);

  function clone(value) {
    if (value == null || typeof value !== 'object') return value;
    try {
      return typeof structuredClone === 'function' ? structuredClone(value) : JSON.parse(JSON.stringify(value));
    } catch {
      return JSON.parse(JSON.stringify(value));
    }
  }

  function decodePointerToken(token) {
    return token.replace(/~1/g, '/').replace(/~0/g, '~');
  }

  // ---- message helpers ----------------------------------------------------

  function messageText(message) {
    const parts = message?.content?.parts;
    if (Array.isArray(parts)) return parts.filter((part) => typeof part === 'string').join('');
    if (typeof message?.content?.text === 'string') return message.content.text;
    return '';
  }

  // Same three explicit signals content-chatgpt-network.js has always used
  // to accept a tool-authored message (async image generation) as the reply.
  function hasExplicitUserVisibleSignal(message) {
    const metadata = message?.metadata || {};
    if (metadata.image_gen_async === true) return true;
    if (metadata.trigger_async_ux === true) return true;
    if (metadata.ui_card) return true;
    const parts = message?.content?.parts;
    return Array.isArray(parts)
      && parts.some((part) => part && typeof part === 'object' && part.content_type === 'image_asset_pointer');
  }

  // "Is this the reply the user sees on screen?" - by visibility, not role.
  function isUserVisibleResponse(message) {
    if (!message || typeof message !== 'object') return false;
    const role = message.author?.role;
    if (!role || role === 'user') return false;
    if (message.metadata?.is_visually_hidden_from_conversation) return false;
    if (message.recipient && message.recipient !== 'all') return false;
    if (!VISIBLE_CONTENT_TYPES.has(message.content?.content_type)) return false;
    if (role === 'assistant') return true;
    if (role === 'tool') return hasExplicitUserVisibleSignal(message);
    // role "system" has been observed authoring a visible reply in the past
    // (RESPONSE_RECONSTRUCTION_REPORT.md) - but every turn also streams
    // several hidden, empty system messages, so require real text.
    if (role === 'system') return Boolean(messageText(message).trim());
    return false;
  }

  // Picks the reply out of a list of messages (stream order or the
  // conversation-fetch order): the last visible "final"-channel message, else
  // the last visible message that has text, else the last visible one at all.
  function pickResponseMessage(messages) {
    const visible = (messages || []).filter(isUserVisibleResponse);
    if (!visible.length) return null;
    const finals = visible.filter((message) => message.channel === 'final');
    if (finals.length) return finals[finals.length - 1];
    const withText = visible.filter((message) => messageText(message).trim() || hasExplicitUserVisibleSignal(message));
    return withText.length ? withText[withText.length - 1] : visible[visible.length - 1];
  }

  // ---- readable text ------------------------------------------------------

  const NAMED_ENTITIES = { amp: '&', quot: '"', apos: "'", nbsp: ' ' };

  function decodeEntitiesOnLine(line) {
    const isTableRow = /^\s*\|/.test(line);
    return line.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (match, body) => {
      let code = null;
      if (body[0] === '#') {
        code = body[1] === 'x' || body[1] === 'X' ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
      } else if (Object.prototype.hasOwnProperty.call(NAMED_ENTITIES, body.toLowerCase())) {
        return NAMED_ENTITIES[body.toLowerCase()];
      } else {
        return match;
      }
      // Keep "<" / ">" escaped (decoding them could turn text into HTML) and
      // keep a literal pipe escaped inside table rows (it would split cells).
      if (!Number.isFinite(code) || code === 60 || code === 62) return match;
      if (code === 124 && isTableRow) return match;
      try { return String.fromCodePoint(code); } catch { return match; }
    });
  }

  // Inline references ChatGPT embeds in reply text, delimited by
  // private-use characters: START kind SEP payload END. Confirmed live
  // (2026-11-19): fallbackMarkdown writes named things as
  //   START "entity" SEP ["software","Claude Code"] END
  // and shows just "Claude Code" on screen. Stripping the whole marker (what
  // the dashboard used to do) turned "such as Claude Code, Cursor, or OpenAI
  // Codex." into "such as , , or ." - so entities become their display name;
  // every other kind (citations, image groups, ...) carries no readable text
  // and is removed. Built with fromCharCode so this file stays plain ASCII.
  const MARKER_START = String.fromCharCode(0xe200);
  const MARKER_SEP = String.fromCharCode(0xe202);
  const MARKER_END = String.fromCharCode(0xe201);
  const INLINE_MARKER_RE = new RegExp(`${MARKER_START}([^${MARKER_SEP}${MARKER_END}]*)${MARKER_SEP}([^${MARKER_END}]*)${MARKER_END}`, 'g');
  const UNCLOSED_MARKER_RE = new RegExp(`${MARKER_START}[^${MARKER_END}]*$`);

  function entityDisplayName(payload) {
    try {
      const parsed = JSON.parse(payload);
      if (Array.isArray(parsed)) {
        if (typeof parsed[1] === 'string' && parsed[1].trim()) return parsed[1];
        const firstString = parsed.find((item) => typeof item === 'string' && item.trim());
        return firstString || '';
      }
      if (parsed && typeof parsed === 'object') return `${parsed.name || parsed.value || parsed.title || ''}`;
    } catch {}
    return '';
  }

  function resolveInlineMarkers(text) {
    if (!`${text || ''}`.includes(MARKER_START)) return text;
    return `${text}`
      .replace(INLINE_MARKER_RE, (match, kind, payload) => (kind === 'entity' ? entityDisplayName(payload) : ''))
      .replace(UNCLOSED_MARKER_RE, '');
  }

  // fallbackMarkdown -> plain, portable markdown:
  //   ":::writing{variant="standard" id="58392"}" ... ":::"  -> just the content
  //   "**VIDEO PROMPT** [Copy]"                               -> no button label
  //   "&#124;" / "&amp;" / "References\:"                     -> "|" / "&" / ":"
  // Code fences are left untouched.
  function cleanFallbackMarkdown(markdown) {
    const out = [];
    let inFence = false;
    `${markdown || ''}`.split('\n').forEach((line) => {
      if (/^\s*(```|~~~)/.test(line)) {
        inFence = !inFence;
        out.push(line);
        return;
      }
      if (inFence) {
        out.push(line);
        return;
      }
      if (/^\s*:::[A-Za-z][\w-]*(\{[^}\n]*\})?\s*$/.test(line) || /^\s*:::\s*$/.test(line)) return;
      let next = line.replace(/[ \t]*\[Copy\][ \t]*$/, '');
      next = resolveInlineMarkers(next);
      next = decodeEntitiesOnLine(next);
      next = next.replace(/\\([:)(])/g, '$1');
      out.push(next);
    });
    return out.join('\n').replace(/\n{3,}/g, '\n\n').trim();
  }

  // For a message WITHOUT fallbackMarkdown: strip the UI wrappers seen in
  // stored replies (<WritingBlock ...>...</WritingBlock>, <text ...>...</text>)
  // keeping their content, turn <Entity category=".." value="Claude Code"/>
  // into its value, and resolve inline private-use markers.
  function cleanGenUiMarkup(text) {
    const source = resolveInlineMarkers(`${text || ''}`);
    if (!/<\/?(WritingBlock|text|Entity)\b/.test(source)) return source;
    return source
      .replace(/<Entity\b[^>]*?\bvalue="([^"]*)"[^>]*\/?>/g, '$1')
      .replace(/<\/Entity>/g, '')
      .replace(/<WritingBlock\b[^>]*>/g, '\n\n')
      .replace(/<\/WritingBlock>/g, '\n\n')
      .replace(/<text\b[^>]*>/g, '')
      .replace(/<\/text>/g, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function toDisplayMarkdown(message) {
    const fallback = message?.metadata?.model_dil_v2?.fallbackMarkdown;
    if (typeof fallback === 'string' && fallback.trim()) return cleanFallbackMarkdown(fallback);
    return cleanGenUiMarkup(messageText(message));
  }

  // ---- stream reducer -----------------------------------------------------

  function createStreamReducer() {
    const messagesById = new Map();
    const order = [];
    let current = null;
    let stickyPointer;
    let stickyOp;
    let lastAppendPointer = DEFAULT_TEXT_POINTER;
    let conversationId = '';
    const stats = {
      frames: 0,
      deltaFrames: 0,
      metaFrames: 0,
      opsApplied: 0,
      messagesSeen: 0,
      unknownOps: [],
      ignoredPointers: 0,
    };

    function upsertMessage(message) {
      const copy = clone(message);
      const id = `${copy?.id || ''}`;
      if (!messagesById.has(id)) {
        order.push(id);
        stats.messagesSeen += 1;
      }
      messagesById.set(id, copy);
      current = copy;
    }

    function applyAtPointer(target, segments, op, value) {
      let node = target;
      for (let i = 0; i < segments.length - 1; i += 1) {
        const key = segments[i];
        if (node[key] == null || typeof node[key] !== 'object') {
          node[key] = /^\d+$/.test(segments[i + 1]) ? [] : {};
        }
        node = node[key];
      }
      const key = segments[segments.length - 1];
      const before = node[key];
      switch (op) {
        case 'append':
          if (typeof value === 'string') {
            node[key] = `${typeof before === 'string' ? before : ''}${value}`;
          } else if (Array.isArray(value)) {
            node[key] = (Array.isArray(before) ? before : []).concat(clone(value));
          } else if (value && typeof value === 'object') {
            node[key] = Object.assign(before && typeof before === 'object' && !Array.isArray(before) ? before : {}, clone(value));
          } else {
            node[key] = value;
          }
          return true;
        case 'add':
        case 'replace':
          node[key] = clone(value);
          return true;
        case 'remove':
          if (Array.isArray(node) && /^\d+$/.test(key)) node.splice(Number(key), 1);
          else delete node[key];
          return true;
        case 'truncate':
          if (typeof before === 'string' && typeof value === 'number') node[key] = before.slice(0, value);
          else if (Array.isArray(before) && typeof value === 'number') before.length = Math.min(before.length, value);
          return true;
        default:
          return false;
      }
    }

    function applyOperation(pointer, op, value) {
      if (op === 'patch') {
        if (Array.isArray(value)) {
          value.forEach((inner) => {
            if (!inner || typeof inner !== 'object') return;
            applyOperation(
              typeof inner.p === 'string' ? inner.p : lastAppendPointer,
              inner.o || 'append',
              inner.v,
            );
          });
        } else if (typeof value === 'string') {
          applyOperation(lastAppendPointer, 'append', value);
        }
        return;
      }

      if (pointer === '') {
        if ((op === 'add' || op === 'replace') && value && typeof value === 'object') {
          if (value.message && typeof value.message === 'object') upsertMessage(value.message);
          if (value.conversation_id && !conversationId) conversationId = `${value.conversation_id}`;
          stats.opsApplied += 1;
        }
        return;
      }

      if (typeof pointer !== 'string' || !pointer.startsWith('/message')) {
        stats.ignoredPointers += 1;
        return;
      }
      if (!current) upsertMessage({ id: '', content: { content_type: 'text', parts: [] } });
      const segments = pointer.slice('/message'.length).split('/').filter(Boolean).map(decodePointerToken);
      if (!segments.length) return;
      if (applyAtPointer(current, segments, op, value)) {
        stats.opsApplied += 1;
        if (op === 'append' && typeof value === 'string') lastAppendPointer = pointer;
      } else if (stats.unknownOps.length < 20) {
        stats.unknownOps.push(`${op}@${pointer}`);
      }
    }

    // Returns what kind of frame this was: 'meta' | 'message' | 'delta' | 'ignored'.
    function pushFrame(frame) {
      if (!frame || typeof frame !== 'object' || Array.isArray(frame)) return 'ignored';
      stats.frames += 1;
      if (frame.conversation_id && !conversationId) conversationId = `${frame.conversation_id}`;

      if (typeof frame.type === 'string') {
        stats.metaFrames += 1;
        return 'meta';
      }
      // Legacy shape: one full message object per frame.
      if (frame.message && typeof frame.message === 'object' && !('v' in frame)) {
        upsertMessage(frame.message);
        if (frame.conversation_id && !conversationId) conversationId = `${frame.conversation_id}`;
        return 'message';
      }
      if (!('v' in frame) && !('p' in frame) && !('o' in frame)) return 'ignored';

      let pointer = typeof frame.p === 'string' ? frame.p : stickyPointer;
      let op = typeof frame.o === 'string' ? frame.o : stickyOp;
      const value = frame.v;
      // A value that is unmistakably a batch of ops / a new message wins over
      // an inherited op that can't apply to it (never observed, but cheap
      // insurance against the sticky state being out of step).
      const looksLikeOpBatch = Array.isArray(value) && value.length > 0
        && value.every((item) => item && typeof item === 'object' && typeof item.p === 'string' && typeof item.o === 'string');
      if (typeof frame.o !== 'string' && looksLikeOpBatch) op = 'patch';
      if (typeof frame.p !== 'string' && typeof frame.o !== 'string'
        && value && typeof value === 'object' && !Array.isArray(value) && value.message && typeof value.message === 'object') {
        pointer = '';
        op = 'add';
      }
      // A bare text delta can't apply at the root: when the inherited pointer
      // is "" (the previous frame added a new message), it continues the
      // reply text - what the pre-sticky parser always assumed for {v:"..."}.
      if (typeof value === 'string' && typeof frame.p !== 'string' && (pointer === '' || pointer === undefined)) {
        pointer = lastAppendPointer;
        if (typeof frame.o !== 'string') op = 'append';
      }
      // Before any explicit p/o has been seen, infer from the value's shape.
      if (op === undefined) {
        if (Array.isArray(value)) op = 'patch';
        else if (value && typeof value === 'object' && value.message) { op = 'add'; pointer = ''; }
        else if (typeof value === 'string') { op = 'append'; pointer = DEFAULT_TEXT_POINTER; }
      }
      if (pointer === undefined && op !== 'patch') pointer = DEFAULT_TEXT_POINTER;
      stickyPointer = pointer;
      stickyOp = op;
      stats.deltaFrames += 1;
      applyOperation(pointer, op, value);
      return 'delta';
    }

    function messages() {
      return order.map((id) => messagesById.get(id)).filter(Boolean);
    }

    function pickResponse() {
      const message = pickResponseMessage(messages());
      if (!message) return null;
      return {
        message,
        id: `${message.id || ''}`,
        rawText: messageText(message),
        displayText: toDisplayMarkdown(message),
        model: `${message.metadata?.model_slug || message.metadata?.resolved_model_slug || ''}`,
        endTurn: message.end_turn === true || message.status === 'finished_successfully',
        status: message.status || '',
      };
    }

    return {
      pushFrame,
      pickResponse,
      messages,
      get conversationId() { return conversationId; },
      get currentMessageId() { return current?.id || null; },
      stats,
    };
  }

  // Splits raw SSE text into parsed JSON frames ("[DONE]" -> the string
  // '[DONE]'; non-JSON data lines are skipped). Used by Node tools/tests; the
  // live pump in content-chatgpt-network.js does its own incremental split.
  function parseSseFrames(text) {
    const frames = [];
    `${text || ''}`.split(/\r?\n\r?\n/).forEach((block) => {
      const data = block
        .split(/\r?\n/)
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trim())
        .join('\n');
      if (!data) return;
      if (data === '[DONE]') { frames.push('[DONE]'); return; }
      try { frames.push(JSON.parse(data)); } catch {}
    });
    return frames;
  }

  const api = {
    createStreamReducer,
    parseSseFrames,
    messageText,
    isUserVisibleResponse,
    hasExplicitUserVisibleSignal,
    pickResponseMessage,
    toDisplayMarkdown,
    cleanFallbackMarkdown,
    cleanGenUiMarkup,
    resolveInlineMarkers,
  };

  try { root.__rmwChatGptStreamReducer = api; } catch {}
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
