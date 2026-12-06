(function installRmwChatGptNetworkTelemetry() {
  // ---- Diagnostic trace (temporary, instrumentation-only) -----------------
  // Forensic instrumentation for the "response_started/response_completed
  // never emitted" investigation - NOT part of the Capture Contract, never
  // becomes a ConversationCaptureEvent, never reaches the backend. Posted
  // unconditionally (not gated on the debug flag here) because the two
  // earliest checkpoints below happen before the isolated world's flag-sync
  // message could possibly have arrived - gating here would silently lose
  // exactly the events most relevant to a content-script-injection-timing
  // hypothesis. The isolated world (content-chatgpt.js) decides whether to
  // actually persist/log what it receives, based on the existing debug flag.
  const TRACE_SOURCE = 'rmw-chatgpt-capture-trace';
  function trace(step, detail) {
    try {
      window.postMessage({
        source: TRACE_SOURCE,
        step,
        at: Date.now(),
        detail: detail || {},
      }, location.origin);
    } catch {}
  }
  trace('content_script_injected_main_world', { href: location.href, readyState: document.readyState });

  if (window.__rmwChatGptNetworkTelemetryInstalled) {
    trace('main_world_script_reinjected_skipped', {});
    return;
  }
  window.__rmwChatGptNetworkTelemetryInstalled = true;

  // MAIN-world network interception for ChatGPT raw capture (Phase 2B).
  // Mirrors content-kling-network.js's philosophy: hook fetch/XHR/history in
  // the page's own JS realm (the isolated world cannot see the page's real
  // fetch/XHR/history calls), then hand off structured signals via
  // window.postMessage to the isolated-world adapter (content-chatgpt.js +
  // content-chatgpt-event-builder.js), which builds Capture Contract events
  // and forwards them to the background worker.
  //
  // Verified pipeline (see backend/providers/chatgpt/EXTENSION_CAPTURE_DESIGN.md
  // and the task brief): POST /backend-api/f/conversation/prepare ->
  // POST /backend-api/f/conversation (SSE) -> GET /backend-api/conversation/{id}/stream_status.
  // Endpoint shapes below beyond that verified pipeline (rename/archive/delete/
  // file upload) are best-effort pattern matches against ChatGPT's publicly
  // documented backend-api surface, NOT confirmed against a live HAR capture -
  // see NETWORK_DISCOVERY_GUIDE.md. Flagged in the Known Risks section of the
  // Phase 2B report; safe by construction because the backend never rejects
  // an unrecognized event_type/shape, it just logs it (CAPTURE_CONTRACT.md).

  const SOURCE = 'rmw-chatgpt-network-telemetry';
  const MAX_TEXT_LENGTH = 40000;
  const MAX_BODY_LENGTH = 20000;

  const PREPARE_URL_RE = /\/backend-api\/f\/conversation\/prepare(?:[/?#]|$)/i;
  // Deliberately does NOT allow a trailing "/" before the terminator (unlike
  // the other URL patterns below) - "/backend-api/f/conversation/prepare"
  // would otherwise also match this, since "/prepare" starts with "/". Order
  // of checks in the fetch/XHR hooks below still checks PREPARE_URL_RE first
  // as a second layer of defense against the same collision.
  const CONVERSATION_SEND_URL_RE = /\/backend-api\/f\/conversation(?:[?#]|$)/i;
  const STREAM_STATUS_URL_RE = /\/backend-api\/conversation\/([^/?#]+)\/stream_status(?:[/?#]|$)/i;
  // Best-effort (not verified live): per-conversation metadata mutations.
  const CONVERSATION_ITEM_URL_RE = /\/backend-api\/conversation\/([^/?#]+)(?:[/?#]|$)/i;
  // Best-effort (not verified live): attachment upload.
  const FILE_UPLOAD_URL_RE = /\/backend-api\/files(?:[/?#]|$)/i;
  const IGNORED_URL_RE = /(telemetry|sentinel|\bping\b|\/stats\b|analytics|heartbeat|beacon)/i;
  const CHATGPT_HOST_RE = /(^|\.)chatgpt\.com$|(^|\.)chat\.openai\.com$/i;

  function isChatGptHost() {
    try {
      return CHATGPT_HOST_RE.test(location.hostname || '');
    } catch {
      return false;
    }
  }

  function toText(value) {
    try {
      if (value == null) return '';
      if (typeof value === 'string') return value;
      if (value instanceof URLSearchParams) return value.toString();
      if (value instanceof FormData) {
        const parts = [];
        value.forEach((entryValue, key) => {
          parts.push(`${key}=${typeof entryValue === 'string' ? entryValue : '[file]'}`);
        });
        return parts.join('&');
      }
      if (value instanceof Blob || value instanceof ArrayBuffer) return '';
      return JSON.stringify(value);
    } catch {
      return '';
    }
  }

  function limitText(value, maxLength = MAX_TEXT_LENGTH) {
    const text = toText(value);
    return text.length > maxLength ? text.slice(0, maxLength) : text;
  }

  // Feature-flag state, synced down from the isolated world (this MAIN-world
  // script has no chrome.storage access at all, so it can't read the flags
  // itself - see content-chatgpt.js's syncFlagsToNetworkScript()). Fails
  // open (capture stays on) until the sync message arrives, since that
  // arrives well before any real user action on a freshly loaded tab.
  let captureEnabled = true;
  let debugEnabled = false;
  let parseFailureCount = 0;

  window.addEventListener('message', (event) => {
    try {
      if (event.source !== window) return;
      if (event.origin !== location.origin) return;
      if (event.data?.source !== 'rmw-chatgpt-capture-orchestrator') return;
      if (event.data?.type !== 'CHATGPT_CAPTURE_FLAGS_SYNC') return;
      captureEnabled = Boolean(event.data.payload?.enabled);
      debugEnabled = Boolean(event.data.payload?.debug);
      syncRawFrameDebugHooks();
    } catch {}
  }, false);

  function parseJson(text) {
    if (!text) return null;
    try {
      return JSON.parse(text);
    } catch {
      parseFailureCount += 1;
      if (debugEnabled) {
        console.debug('[RMW ChatGPT Network] JSON parse failure', {
          totalParseFailures: parseFailureCount,
          textLength: text.length,
        });
      }
      return null;
    }
  }

  function normalizeUrl(input) {
    try {
      if (typeof input === 'string') return new URL(input, location.href).href;
      if (input && typeof input.url === 'string') return new URL(input.url, location.href).href;
    } catch {}
    return `${input || ''}`;
  }

  function postSignal(type, payload) {
    if (!captureEnabled) return; // single choke point for the enableCapture/enableNetworkCapture kill switch
    try {
      window.postMessage({ source: SOURCE, type, payload: { ...payload, capturedAt: Date.now() } }, location.origin);
    } catch {}
  }

  // ---- prompt-attachment bytes: URL.createObjectURL hook -----------------
  // The reliable, entry-method-agnostic capture point for an image a user
  // adds to a prompt. content-chatgpt-attachment-capture.js's DOM
  // change/drop/paste listeners run in the isolated world and miss any path
  // that never bubbles a DOM event to `document` - a file chosen through a
  // control inside a closed shadow root (change events are composed:false and
  // never cross the boundary), a drag straight from the thread, an OS "share
  // to" target, etc. But ChatGPT always calls URL.createObjectURL on the
  // File/Blob to paint the composer thumbnail, whatever the entry path, so
  // hooking that in the page's own realm catches every one. Bytes are read
  // here and handed to the same isolated-world pending buffer via postSignal;
  // the isolated side correlates them to the prompt (by filename, then by
  // count) exactly as it already does for the DOM-captured path.
  (function installObjectUrlAttachmentHook() {
    if (!isChatGptHost()) return;
    let NativeCreateObjectURL;
    try {
      NativeCreateObjectURL = URL.createObjectURL;
    } catch { return; }
    if (typeof NativeCreateObjectURL !== 'function') return;

    const MAX_ATTACHMENT_BYTES = 12 * 1024 * 1024; // a touch above the isolated side's own cap - it does the final gate
    const seenBlobs = new WeakSet();
    const hasFile = typeof File !== 'undefined';

    URL.createObjectURL = function rmwChatGptCreateObjectURL(obj) {
      try {
        // Deliberately gated on `File`, not bare `Blob`: a user's composer
        // attachment is always a real File (from an <input>, a DataTransfer,
        // or the clipboard), whereas ChatGPT object-URLs plenty of nameless
        // image *Blobs* internally (e.g. a generated image it fetched) that
        // must NOT be mistaken for prompt uploads.
        if (hasFile
          && obj instanceof File
          && /^image\//i.test(obj.type || '')
          && obj.size > 0
          && obj.size <= MAX_ATTACHMENT_BYTES
          && !seenBlobs.has(obj)) {
          seenBlobs.add(obj);
          const fileName = obj.name || '';
          const reader = new FileReader();
          reader.onload = () => {
            postSignal('CHATGPT_ATTACHMENT_FILE_SEEN', {
              fileName,
              mimeType: obj.type || 'image/png',
              sizeBytes: obj.size,
              dataUrl: reader.result,
            });
          };
          reader.onerror = () => {};
          reader.readAsDataURL(obj);
        }
      } catch {}
      return NativeCreateObjectURL.call(this, obj);
    };

    // Secondary catch: a composer that renders its thumbnail from a data URL
    // instead of an object URL. Same File-only gate, same signal.
    try {
      const proto = FileReader && FileReader.prototype;
      const nativeReadAsDataURL = proto && proto.readAsDataURL;
      if (typeof nativeReadAsDataURL === 'function') {
        proto.readAsDataURL = function rmwChatGptReadAsDataURL(blob) {
          try {
            if (hasFile
              && blob instanceof File
              && /^image\//i.test(blob.type || '')
              && blob.size > 0
              && blob.size <= MAX_ATTACHMENT_BYTES
              && !seenBlobs.has(blob)) {
              seenBlobs.add(blob);
              const fileName = blob.name || '';
              const sideReader = new FileReader();
              sideReader.onload = () => {
                postSignal('CHATGPT_ATTACHMENT_FILE_SEEN', {
                  fileName,
                  mimeType: blob.type || 'image/png',
                  sizeBytes: blob.size,
                  dataUrl: sideReader.result,
                });
              };
              sideReader.onerror = () => {};
              sideReader.readAsDataURL(blob);
            }
          } catch {}
          return nativeReadAsDataURL.apply(this, arguments);
        };
      }
    } catch {}
  })();

  // Cookie-only auth (credentials: 'include') is NOT enough for every
  // /backend-api/ endpoint - confirmed live: content-chatgpt.js's own
  // authoritative-fetch call to /backend-api/conversations/{id} got a
  // straight 401 despite valid cookies, while the exact same GET (captured
  // manually from DevTools) succeeded with an explicit `authorization: Bearer
  // <token>` header the page's own React app attaches. That token isn't
  // reachable from the isolated world (separate JS realm from the page), but
  // this file already runs in the MAIN world and already intercepts every
  // outgoing /backend-api/ call - so it can observe the same header the page
  // itself sends and hand it across via postSignal. Cached (not re-read per
  // call) since the conversation-send request is the one call per turn
  // guaranteed to carry a currently-valid token (it's the request that just
  // succeeded, producing the very response we're about to fetch).
  let lastKnownAuthorizationHeader = null;
  function extractAuthorizationHeader(input, init) {
    try {
      const headers = init?.headers ?? (input && typeof input === 'object' ? input.headers : null);
      if (!headers) return null;
      if (typeof headers.get === 'function') return headers.get('authorization') || headers.get('Authorization') || null;
      if (Array.isArray(headers)) {
        const found = headers.find(([key]) => `${key}`.toLowerCase() === 'authorization');
        return found ? found[1] : null;
      }
      for (const key of Object.keys(headers)) {
        if (key.toLowerCase() === 'authorization') return headers[key];
      }
    } catch {}
    return null;
  }

  async function requestBodyFromFetchArgs(input, init) {
    if (init && Object.prototype.hasOwnProperty.call(init, 'body')) {
      return limitText(init.body, MAX_BODY_LENGTH);
    }
    try {
      if (input && typeof input.clone === 'function') {
        return limitText(await input.clone().text(), MAX_BODY_LENGTH);
      }
    } catch {}
    return '';
  }

  function shouldIgnoreUrl(url) {
    return IGNORED_URL_RE.test(url || '');
  }

  // ---- Conversation identity helpers ------------------------------------

  function extractCurrentConversationIdFromUrl(url = location.href) {
    try {
      const match = new URL(url, location.href).pathname.match(/\/c\/([^/?#]+)/i);
      return match ? match[1] : '';
    } catch {
      return '';
    }
  }

  // ---- prepare / conversation send ---------------------------------------

  function extractPromptFromRequestJson(requestJson) {
    if (!requestJson || typeof requestJson !== 'object') return null;
    const messages = Array.isArray(requestJson.messages) ? requestJson.messages : [];
    const lastUserMessage = [...messages].reverse().find((message) => {
      const role = message?.author?.role || message?.role;
      return role === 'user';
    });
    const parts = lastUserMessage?.content?.parts;
    const text = Array.isArray(parts)
      ? parts.filter((part) => typeof part === 'string').join('\n')
      : (typeof lastUserMessage?.content === 'string' ? lastUserMessage.content : '');

    const attachments = Array.isArray(lastUserMessage?.metadata?.attachments)
      ? lastUserMessage.metadata.attachments.map((attachment) => ({
        type: `${attachment?.mimeType || attachment?.mime_type || ''}`.startsWith('image/') ? 'image' : 'file',
        name: `${attachment?.name || attachment?.file_name || ''}`.slice(0, 300),
        url: undefined,
      }))
      : [];

    return {
      text: limitText(text, 20000),
      model: `${requestJson.model || ''}`.trim(),
      conversationId: `${requestJson.conversation_id || ''}`.trim(),
      parentMessageId: `${requestJson.parent_message_id || ''}`.trim(),
      action: `${requestJson.action || ''}`.trim(),
      // Whether *this* request carries a new user-authored message at all -
      // used to tell an edit-and-resend apart from a pure regenerate below,
      // both of which share action: "variant"/"regenerate" in the observed
      // public ChatGPT API shape.
      hasUserMessage: messages.some((message) => (message?.author?.role || message?.role) === 'user'),
      newMessageId: `${lastUserMessage?.id || ''}`.trim(),
      attachments,
    };
  }

  function handlePrepareRequest(url, requestJson) {
    const prompt = extractPromptFromRequestJson(requestJson);
    if (!prompt) return;
    postSignal('CHATGPT_PREPARE_DETECTED', {
      url,
      conversationId: prompt.conversationId,
      model: prompt.model,
    });
  }

  function isRegenerateAction(action) {
    return /^(variant|regenerate)$/i.test(action || '');
  }

  function handleConversationSendRequest(url, requestJson) {
    const prompt = extractPromptFromRequestJson(requestJson);
    if (!prompt) return null;

    if (isRegenerateAction(prompt.action)) {
      // Best-effort (not verified live): the public ChatGPT API shape uses
      // the same action ("variant"/"regenerate") for both a plain
      // "regenerate this response" (no new user message attached) and an
      // "edit this message and resend" (a new user message replacing the
      // original is included). hasUserMessage is how we tell them apart -
      // a pure regenerate emits neither prompt_captured nor message_edited,
      // only response_started/response_completed for the new turn.
      if (prompt.hasUserMessage && prompt.text) {
        postSignal('CHATGPT_MESSAGE_EDITED', {
          conversationId: prompt.conversationId,
          originalMessageId: prompt.parentMessageId,
          newMessageId: prompt.newMessageId || undefined,
          newText: prompt.text,
        });
      }
    } else if (prompt.text || prompt.attachments.length > 0) {
      // prompt.text alone used to gate this: an image-only message (no
      // caption) has empty text but a real attachment, and was silently
      // dropped - a LOSSLESS-contract violation (CAPTURE_CONTRACT.md), not
      // just a missing preview. hasUserMessage is already implied here
      // (extractPromptFromRequestJson only returns a non-null lastUserMessage
      // when one exists).
      postSignal('CHATGPT_PROMPT_SUBMITTED', {
        conversationId: prompt.conversationId,
        parentMessageId: prompt.parentMessageId,
        newMessageId: prompt.newMessageId || undefined,
        model: prompt.model,
        text: prompt.text,
        attachments: prompt.attachments,
        isNewConversation: !prompt.conversationId,
      });
    }

    return prompt;
  }

  function looksLikeMarkdown(text) {
    return /(^|\n)#{1,6}\s|\*\*[^*]+\*\*|`[^`]+`|(^|\n)[-*]\s/.test(text || '');
  }

  function looksLikeTable(text) {
    return /\|.+\|\n\|[-:| ]+\|/.test(text || '');
  }

  function extractCodeBlocks(text) {
    const blocks = [];
    const pattern = /```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g;
    let match = pattern.exec(text || '');
    while (match && blocks.length < 20) {
      blocks.push({ language: match[1] || undefined, code: limitText(match[2], 8000) });
      match = pattern.exec(text || '');
    }
    return blocks;
  }

  // One correlation id per outgoing conversation-send request, so
  // response_started fires exactly once per turn and response_completed
  // carries the fully assembled reply - never raw streaming deltas (see
  // CAPTURE_CONTRACT.md "Streaming capture").
  let turnSequence = 0;

  // ---- Raw frame archive (module-level, MAIN world) ------------------------
  // Untruncated record of the frames this page has seen, for offline replay
  // (protocol-replay-engine.js). Frames are never mutated after archiving -
  // chatgpt-stream-reducer.js clones everything it stores (the old parser
  // assigned frame objects into its working message and patched them in
  // place, which silently rewrote the archive). Capped so a long-lived tab
  // doesn't grow without bound.
  //
  // MNT-001 (round 10): only while capture DEBUG is on (CHATGPT_CAPTURE_FLAGS_SYNC). It
  // used to run for every user all the time - up to 3000 full conversation frames kept in
  // the page's memory and exposed on window with export/clear hooks. Switching debug off
  // empties the archive and removes the hooks.
  const MAX_ARCHIVED_FRAMES = 3000;
  const rawFrameArchive = [];
  function archiveRawFrame(correlationId, frameIndex, frame) {
    if (!debugEnabled) return;
    rawFrameArchive.push({ correlationId, frameIndex, arrivalTimestamp: Date.now(), frame });
    if (rawFrameArchive.length > MAX_ARCHIVED_FRAMES) rawFrameArchive.splice(0, rawFrameArchive.length - MAX_ARCHIVED_FRAMES);
  }
  function syncRawFrameDebugHooks() {
    try {
      if (!debugEnabled) {
        rawFrameArchive.length = 0;
        delete window.__rmwRawFrameArchive;
        delete window.__rmwExportRawFrames;
        delete window.__rmwClearRawFrameArchive;
        return;
      }
      installRawFrameDebugHooks();
    } catch {}
  }
  function installRawFrameDebugHooks() {
    window.__rmwRawFrameArchive = rawFrameArchive;
    window.__rmwExportRawFrames = () => {
      const filename = `raw-frame-archive-${new Date().toISOString().replace(/[:.]/g, '-')}.json`;
      const blob = new Blob([JSON.stringify(rawFrameArchive, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      return { entries: rawFrameArchive.length, filename };
    };
    window.__rmwClearRawFrameArchive = () => { rawFrameArchive.length = 0; };
  }

  // ---- Conversation-send stream pump -----------------------------------------
  // All wire-format knowledge lives in chatgpt-stream-reducer.js (loaded just
  // before this file in the same MAIN world - see manifest.json): sticky p/o
  // delta frames, several messages per turn, which message is the visible
  // reply, and the clean markdown rendering of UI-component replies. This
  // function only splits the SSE byte stream into frames, feeds the reducer,
  // and emits the started/completed signals.
  async function pumpConversationStream(response, requestPrompt) {
    const correlationId = `turn_${Date.now()}_${(turnSequence += 1)}`;
    trace('pump_conversation_stream_entered', { correlationId, conversationId: requestPrompt?.conversationId || null });

    const reducerApi = window.__rmwChatGptStreamReducer;
    const reducer = reducerApi && typeof reducerApi.createStreamReducer === 'function'
      ? reducerApi.createStreamReducer()
      : null;
    if (!reducer) {
      // Manifest/load-order problem. Still emit the degraded completion at
      // the end so the isolated world's rendered-DOM fallback can recover
      // the text, rather than losing the turn.
      trace('stream_reducer_missing', { correlationId });
    }

    const reader = response.body?.getReader?.();
    trace('reader_acquisition', { correlationId, readerAcquired: Boolean(reader) });
    if (!reader) {
      trace('pump_conversation_stream_exited_no_reader', { correlationId });
      return;
    }

    const decoder = new TextDecoder('utf-8');
    let buffer = '';
    let frameIndex = 0;
    let startedFired = false;
    let finalized = false;
    let stopReason = '';
    let conversationId = requestPrompt?.conversationId || '';
    const requestModel = requestPrompt?.model || '';

    function responseMessageVisible() {
      if (!reducer) return null;
      return reducerApi.pickResponseMessage(reducer.messages());
    }

    function emitStarted(messageId, model) {
      startedFired = true;
      if (debugEnabled) {
        console.debug('[RMW ChatGPT Network] response_started detected', { conversationId, messageId, model });
      }
      trace('response_started_emitted', { correlationId, conversationId, assistantMessageId: messageId || null });
      postSignal('CHATGPT_RESPONSE_STARTED', {
        conversationId: conversationId || null,
        messageId: messageId || null,
        model,
        correlationId,
        authorizationHeader: lastKnownAuthorizationHeader,
      });
    }

    function handleFrame(rawEvent) {
      const dataLines = rawEvent
        .split('\n')
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trim());
      if (!dataLines.length) return;
      const dataText = dataLines.join('\n');
      if (dataText === '[DONE]') {
        finalize('done_sentinel');
        return;
      }
      const frame = parseJson(dataText);
      if (!frame || typeof frame !== 'object') return;
      frameIndex += 1;
      if (frameIndex === 1) trace('first_json_frame_parsed', { correlationId, frameKeys: Object.keys(frame) });
      archiveRawFrame(correlationId, frameIndex, frame);
      if (frame.error) stopReason = 'error';
      if (!reducer) return;

      reducer.pushFrame(frame);
      if (!conversationId && reducer.conversationId) conversationId = reducer.conversationId;

      if (!startedFired) {
        const message = responseMessageVisible();
        if (message) {
          trace('assistant_role_detected', {
            correlationId,
            messageId: message.id || null,
            role: message.author?.role || null,
            channel: message.channel || null,
            frameIndex,
          });
          emitStarted(`${message.id || ''}`, `${message.metadata?.model_slug || message.metadata?.resolved_model_slug || requestModel}`);
        }
      }
    }

    function printProtocolSummary(outcome, picked) {
      const summary = {
        correlationId,
        conversationId,
        assistantMessageId: picked?.id || null,
        outcome,
        framesReceived: frameIndex,
        reducerStats: reducer ? { ...reducer.stats, unknownOps: [...reducer.stats.unknownOps] } : null,
        messages: reducer
          ? reducer.messages().map((message) => `${(message.id || '').slice(0, 8)}:${message.author?.role || '?'}:${message.content?.content_type || '?'}:${message.channel || '-'}`)
          : null,
        rawTextLength: picked ? picked.rawText.length : 0,
        finalTextLength: picked ? picked.displayText.length : 0,
      };
      trace('protocol_summary', summary);
      if (debugEnabled) console.debug('[RMW ChatGPT Network] PROTOCOL SUMMARY', summary);
    }

    function finalize(calledFrom) {
      trace('finalize_called', { correlationId, calledFrom: calledFrom || 'unknown', alreadyFinalized: finalized, startedFired });
      if (finalized) return;
      finalized = true;

      const picked = reducer ? reducer.pickResponse() : null;
      const isNewConversation = !requestPrompt?.conversationId && Boolean(conversationId);

      if (!picked) {
        // No visible reply was reconstructed (unknown wire change, reducer
        // missing, aborted before the reply began). Emit a degraded, empty
        // completion instead of nothing: content-chatgpt.js then recovers
        // the text from the rendered DOM (captureRenderedDomText). STARTED
        // goes first so its markTurnStarted/consumeTurn bookkeeping accepts
        // the completion.
        if (debugEnabled) {
          console.debug('[RMW ChatGPT Network] stream ended with no visible reply reconstructed', { conversationId, calledFrom });
        }
        trace('finalize_exited_no_response_started', { correlationId });
        printProtocolSummary('no_response_started', null);
        const resolvedConversationId = conversationId || null;
        if (!startedFired) {
          postSignal('CHATGPT_RESPONSE_STARTED', {
            conversationId: resolvedConversationId,
            messageId: null,
            model: requestModel,
            correlationId,
          });
        }
        trace('finalize_no_response_started_fallback_emitted', { correlationId, conversationId: resolvedConversationId, textLength: 0 });
        postSignal('CHATGPT_RESPONSE_COMPLETED', {
          conversationId: resolvedConversationId,
          messageId: null,
          // Lets content-chatgpt.js wait for the reply to THIS prompt via the
          // conversation endpoint - confirmed live (2026-11-19, Plus,
          // gpt-6-thinking, image prompt): the stream closed ~1s after send
          // with no reply in it and the reply was produced in the background.
          promptMessageId: requestPrompt?.newMessageId || null,
          model: requestModel,
          text: '',
          codeBlocks: [],
          hasMarkdown: false,
          hasTables: false,
          stopReason: 'no_response_started',
          correlationId,
          isNewConversation,
          authorizationHeader: lastKnownAuthorizationHeader,
        });
        if (isNewConversation) {
          postSignal('CHATGPT_CONVERSATION_CREATED', { conversationId, model: requestModel });
        }
        return;
      }

      const model = picked.model || requestModel;
      if (!startedFired) emitStarted(picked.id, model);
      if (!stopReason) {
        if (picked.endTurn) stopReason = 'end_turn';
        else if (calledFrom === 'stream_error_catch') stopReason = 'aborted';
      }
      const text = picked.displayText;
      if (debugEnabled) {
        console.debug('[RMW ChatGPT Network] finalize() sending response_completed', {
          conversationId,
          messageId: picked.id,
          textLength: text.length,
          rawTextLength: picked.rawText.length,
          stopReason,
        });
      }
      trace('response_completed_emitted', { correlationId, conversationId, textLength: text.length, stopReason });
      printProtocolSummary('completed', picked);
      postSignal('CHATGPT_RESPONSE_COMPLETED', {
        conversationId,
        messageId: picked.id,
        promptMessageId: requestPrompt?.newMessageId || null,
        model,
        // text = what the user saw, as clean markdown (UI-component markup
        // replaced by ChatGPT's own fallbackMarkdown rendering); rawText =
        // the message's literal content.parts, only when it differs.
        text,
        rawText: picked.rawText !== text ? picked.rawText : undefined,
        codeBlocks: extractCodeBlocks(text),
        hasMarkdown: looksLikeMarkdown(text),
        hasTables: looksLikeTable(text),
        stopReason,
        correlationId,
        isNewConversation,
        authorizationHeader: lastKnownAuthorizationHeader,
      });
      if (isNewConversation) {
        postSignal('CHATGPT_CONVERSATION_CREATED', { conversationId, model });
      }
    }

    function safeHandleFrame(rawEvent) {
      try {
        handleFrame(rawEvent);
      } catch (frameError) {
        // One bad frame must never take the whole turn down with it.
        trace('handle_frame_threw', { correlationId, frameIndex, error: `${frameError?.message || frameError}` });
        if (debugEnabled) {
          console.debug('[RMW ChatGPT Network] handleFrame threw on one frame - continuing', {
            error: frameError?.message || frameError,
            rawEventPreview: rawEvent.slice(0, 500),
          });
        }
      }
    }

    function drainBuffer() {
      buffer = buffer.replace(/\r\n/g, '\n');
      let boundary = buffer.indexOf('\n\n');
      while (boundary !== -1) {
        const rawEvent = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        safeHandleFrame(rawEvent);
        boundary = buffer.indexOf('\n\n');
      }
    }

    try {
      // eslint-disable-next-line no-constant-condition
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        const chunk = decoder.decode(value, { stream: true });
        if (frameIndex === 0 && !buffer) {
          trace('first_chunk_decoded', { correlationId, decodedLength: chunk.length, preview: chunk.slice(0, 300) });
        }
        buffer += chunk;
        drainBuffer();
      }
      buffer += decoder.decode();
      drainBuffer();
      if (buffer.trim()) safeHandleFrame(buffer);
      finalize('read_loop_ended');
    } catch (streamError) {
      // ChatGPT aborts its own fetch right after "[DONE]" (confirmed live -
      // AbortError on every normal turn), so reaching here with finalized
      // already true is the normal case, not a failure.
      trace('stream_read_loop_error', { correlationId, startedFired, alreadyFinalized: finalized, error: `${streamError?.message || streamError}` });
      if (!finalized) {
        // Navigation / stop button mid-reply: keep whatever was assembled
        // (lossless capture per CAPTURE_CONTRACT.md), but only if a reply had
        // actually begun - otherwise there is nothing worth recording.
        const picked = reducer ? reducer.pickResponse() : null;
        if (startedFired && picked && picked.rawText) {
          finalize('stream_error_catch');
        }
      }
    }
  }

  // ---- stream_status polling (auxiliary confirmation only) ---------------

  function handleStreamStatus(url, responseJson) {
    const match = url.match(STREAM_STATUS_URL_RE);
    const conversationId = match ? match[1] : '';
    if (!conversationId) return;
    postSignal('CHATGPT_STREAM_STATUS', {
      conversationId,
      status: `${responseJson?.status || responseJson?.state || ''}`,
    });
  }

  // ---- conversation mutation (rename/archive/delete) - best effort -------

  function handleConversationMutation(url, method, requestJson) {
    if (!/^(PATCH|DELETE)$/.test(method)) return;
    const match = url.match(CONVERSATION_ITEM_URL_RE);
    const conversationId = match ? match[1] : '';
    if (!conversationId || CONVERSATION_SEND_URL_RE.test(url) || PREPARE_URL_RE.test(url)) return;

    if (method === 'DELETE' || requestJson?.is_visible === false) {
      postSignal('CHATGPT_CONVERSATION_MUTATED', {
        conversationId,
        kind: 'deleted',
        detectedVia: 'explicit_delete_action',
      });
      return;
    }
    if (typeof requestJson?.title === 'string') {
      postSignal('CHATGPT_CONVERSATION_MUTATED', {
        conversationId,
        kind: 'renamed',
        newTitle: requestJson.title,
      });
      return;
    }
    if (typeof requestJson?.is_archived === 'boolean') {
      postSignal('CHATGPT_CONVERSATION_MUTATED', {
        conversationId,
        kind: 'archived',
        archived: requestJson.is_archived,
      });
      return;
    }
    if (requestJson && typeof requestJson === 'object') {
      postSignal('CHATGPT_CONVERSATION_MUTATED', {
        conversationId,
        kind: 'updated',
        changedFields: Object.keys(requestJson).slice(0, 20),
        values: requestJson,
      });
    }
  }

  // ---- file upload (best effort) -----------------------------------------

  function handleFileUploadRequest(requestJson) {
    const fileName = `${requestJson?.file_name || requestJson?.name || ''}`.trim();
    if (!fileName) return;
    postSignal('CHATGPT_FILE_UPLOAD_DETECTED', {
      fileName: fileName.slice(0, 300),
      mimeType: `${requestJson?.mime_type || requestJson?.content_type || ''}`.trim() || undefined,
      sizeBytes: Number(requestJson?.file_size || requestJson?.size || 0) || undefined,
      attachedTo: 'prompt',
    });
  }

  function routeInterceptedRequest({ url, method, requestJson }) {
    if (shouldIgnoreUrl(url)) return;
    if (PREPARE_URL_RE.test(url) && method === 'POST') {
      handlePrepareRequest(url, requestJson);
      return;
    }
    if (FILE_UPLOAD_URL_RE.test(url) && method === 'POST') {
      handleFileUploadRequest(requestJson);
      return;
    }
    if (CONVERSATION_ITEM_URL_RE.test(url) && !CONVERSATION_SEND_URL_RE.test(url) && !PREPARE_URL_RE.test(url)) {
      handleConversationMutation(url, method, requestJson);
    }
  }

  // ---- history/SPA navigation ---------------------------------------------

  let lastNavConversationId = extractCurrentConversationIdFromUrl();

  // Debounced (not immediate) - confirmed live: starting a new chat makes
  // ChatGPT's own router write an optimistic, locally-generated placeholder
  // id into the address bar (observed shape: /c/WEB:<uuid>) via pushState,
  // then replace it with the real server-assigned conversation id a moment
  // later once the send completes. Firing a conversation_opened event on
  // every pushState/replaceState/popstate (as this used to) faithfully
  // recorded that placeholder as its own permanent, empty ConversationRecord
  // - real URL, real id, just never revisited because the browser moved on
  // to the real id within well under a second. Waiting for the URL to hold
  // still for NAV_CHANGE_DEBOUNCE_MS means only the id that's actually still
  // there afterward gets reported; a superseded intermediate id never does,
  // since its scheduled post is cancelled by the next change before it fires.
  const NAV_CHANGE_DEBOUNCE_MS = 600;
  let navChangeDebounceTimer = null;

  function reportNavIfChanged() {
    const conversationId = extractCurrentConversationIdFromUrl();
    if (conversationId === lastNavConversationId) return;
    lastNavConversationId = conversationId;
    if (navChangeDebounceTimer) clearTimeout(navChangeDebounceTimer);
    navChangeDebounceTimer = setTimeout(() => {
      navChangeDebounceTimer = null;
      postSignal('CHATGPT_NAV_CHANGED', {
        url: location.href,
        conversationId,
        isNewConversation: !conversationId,
      });
    }, NAV_CHANGE_DEBOUNCE_MS);
  }

  ['pushState', 'replaceState'].forEach((methodName) => {
    try {
      const original = history[methodName];
      if (typeof original !== 'function') return;
      history[methodName] = function rmwChatGptHistoryPatch(...args) {
        const result = original.apply(this, args);
        try { reportNavIfChanged(); } catch {}
        return result;
      };
    } catch {}
  });

  window.addEventListener('popstate', () => {
    try { reportNavIfChanged(); } catch {}
  });

  // ---- fetch hook ----------------------------------------------------------

  const originalFetch = window.fetch;
  trace('fetch_patch_attempt', { isChatGptHost: isChatGptHost(), hasOriginalFetch: typeof originalFetch === 'function' });
  if (isChatGptHost() && typeof originalFetch === 'function') {
    window.fetch = async function rmwChatGptFetch(input, init) {
      const method = `${init?.method || input?.method || 'GET'}`.toUpperCase();
      const url = normalizeUrl(input);
      if (CONVERSATION_SEND_URL_RE.test(url) && method === 'POST') {
        trace('fetch_intercepted', { method, url });
      }
      const response = await originalFetch.apply(this, arguments);
      if (CONVERSATION_SEND_URL_RE.test(url) && method === 'POST') {
        trace('response_received', { url, status: response.status, bodyExists: Boolean(response.body) });
      }

      try {
        if (shouldIgnoreUrl(url)) return response;

        if (PREPARE_URL_RE.test(url) && method === 'POST') {
          const requestText = await requestBodyFromFetchArgs(input, init);
          routeInterceptedRequest({ url, method, requestJson: parseJson(requestText) });
          return response;
        }

        if (CONVERSATION_SEND_URL_RE.test(url) && method === 'POST') {
          const authHeader = extractAuthorizationHeader(input, init);
          if (authHeader) lastKnownAuthorizationHeader = authHeader;
          const requestText = await requestBodyFromFetchArgs(input, init);
          const requestJson = parseJson(requestText);
          const prompt = handleConversationSendRequest(url, requestJson);
          trace('conversation_send_request_parsed', { conversationId: prompt?.conversationId || null, hasPrompt: Boolean(prompt) });

          // response.clone() can legitimately throw (TypeError: body already
          // used/locked) - previously that exception was swallowed silently
          // by this function's outer try/catch below, indistinguishable from
          // every other silent failure. Local try/catch here changes nothing
          // about the resulting behavior (the outer catch was already a
          // no-op, and this still returns the original `response` either
          // way) - it only makes an otherwise-invisible failure observable.
          let cloned;
          try {
            cloned = response.clone();
          } catch (cloneError) {
            trace('response_clone_failed', { error: `${cloneError?.message || cloneError}` });
            return response;
          }

          const contentType = `${cloned.headers?.get?.('content-type') || ''}`;
          // Previously gated strictly on content-type === text/event-stream -
          // if ChatGPT ever serves this response under a different/missing
          // content-type (proxy stripping the header, a non-SSE streaming
          // format, etc.), pumpConversationStream was never even invoked and
          // response_started/response_completed silently never fired, with
          // no log anywhere to explain why (all prior debug logging lived
          // INSIDE pumpConversationStream, which never ran). Now: log the
          // real content-type unconditionally, and attempt the SSE pump
          // whenever there's a body to read at all, not just on an exact
          // content-type match - worst case for a genuinely non-streaming
          // response is a harmless no-op (no "data:"-prefixed lines found).
          if (debugEnabled) {
            console.debug('[RMW ChatGPT Network] conversation-send response', {
              contentType,
              hasBody: Boolean(cloned.body),
              status: cloned.status,
            });
          }
          trace('response_cloned', { contentType, cloneBodyExists: Boolean(cloned.body), status: cloned.status });
          if (cloned.body) {
            trace('pump_conversation_stream_invoking', { conversationId: prompt?.conversationId || null });
            pumpConversationStream(cloned, prompt).catch((error) => {
              trace('pump_conversation_stream_rejected', { error: `${error?.message || error}` });
              if (debugEnabled) console.debug('[RMW ChatGPT Network] pumpConversationStream failed', error);
            });
          } else {
            trace('pump_conversation_stream_skipped_no_body', {});
          }
          return response;
        }

        if (STREAM_STATUS_URL_RE.test(url) && method === 'GET') {
          response.clone().text().then((text) => {
            handleStreamStatus(url, parseJson(limitText(text)));
          }).catch(() => {});
          return response;
        }

        if (FILE_UPLOAD_URL_RE.test(url) && method === 'POST') {
          const requestText = await requestBodyFromFetchArgs(input, init);
          routeInterceptedRequest({ url, method, requestJson: parseJson(requestText) });
          return response;
        }

        if (CONVERSATION_ITEM_URL_RE.test(url) && /^(PATCH|DELETE)$/.test(method)) {
          const requestText = await requestBodyFromFetchArgs(input, init);
          routeInterceptedRequest({ url, method, requestJson: parseJson(requestText) });
          return response;
        }
      } catch {}

      return response;
    };
  }

  // ---- XHR hook (fallback path for any XHR-based calls) --------------------

  const OriginalXhr = window.XMLHttpRequest;
  if (isChatGptHost() && typeof OriginalXhr === 'function') {
    const originalOpen = OriginalXhr.prototype.open;
    const originalSend = OriginalXhr.prototype.send;

    OriginalXhr.prototype.open = function rmwChatGptXhrOpen(method, url) {
      this.__rmwChatGptMethod = `${method || 'GET'}`.toUpperCase();
      this.__rmwChatGptUrl = normalizeUrl(url);
      return originalOpen.apply(this, arguments);
    };

    OriginalXhr.prototype.send = function rmwChatGptXhrSend(body) {
      const method = this.__rmwChatGptMethod || 'GET';
      const url = this.__rmwChatGptUrl || '';
      const requestText = limitText(body, MAX_BODY_LENGTH);

      this.addEventListener('loadend', () => {
        try {
          if (shouldIgnoreUrl(url)) return;
          const requestJson = parseJson(requestText);

          if (PREPARE_URL_RE.test(url) && method === 'POST') {
            routeInterceptedRequest({ url, method, requestJson });
            return;
          }
          if (FILE_UPLOAD_URL_RE.test(url) && method === 'POST') {
            routeInterceptedRequest({ url, method, requestJson });
            return;
          }
          if (STREAM_STATUS_URL_RE.test(url) && method === 'GET') {
            handleStreamStatus(url, parseJson(limitText(this.responseText)));
            return;
          }
          if (CONVERSATION_ITEM_URL_RE.test(url) && /^(PATCH|DELETE)$/.test(method)) {
            routeInterceptedRequest({ url, method, requestJson });
          }
          // Note: ChatGPT's conversation-send/SSE path is fetch-based in
          // practice, not XHR - the streaming reader above only supports
          // fetch's ReadableStream. If XHR-based streaming is ever observed
          // live, this branch needs its own SSE pump against
          // this.responseText polled incrementally (XHR does support
          // readyState 3 partial responses) - documented as a Known Risk.
        } catch {}
      });

      return originalSend.apply(this, arguments);
    };
  }
})();
