(function installRmwKlingNetworkTelemetry() {
  if (window.__rmwKlingNetworkTelemetryInstalled) return;
  window.__rmwKlingNetworkTelemetryInstalled = true;

  const SOURCE = 'rmw-kling-network-telemetry';
  const MAX_TEXT_LENGTH = 120000;
  const MAX_BODY_LENGTH = 12000;
  const MAX_MEDIA_ASSETS = 8;
  const GENERATION_URL_RE = /(generate|generation|submit|create|infer|aigc|image|video|task)/i;
  const WALLET_URL_RE = /(balance|wallet|credits?|credit)/i;
  const TRADE_HISTORY_URL_RE = /\/(?:api|v\d+)\/[^?#]*(?:account\/trade|trade|consume|consumption|credit[^?#]*(?:history|record|detail)|billing[^?#]*(?:history|record))(?:[/?#]|$)/i;
  const ASSET_HISTORY_URL_RE = /\/(?:api|v\d+)\/[^?#]*(?:task\/status|task[^?#]*(?:detail|info|list|history|record|result)|assets?|works?|materials?|history|records?|project[^?#]*(?:asset|work))(?:[/?#]|$)/i;
  const EXCLUDED_URL_RE = /(balance|wallet|account|user|profile|history|list|records?|assets?|works?|notifications?|message|comment|feed|search|recommend|config|price|pricing|package|membership|subscription)/i;
  const URL_RE = /(kling\.ai|klingai\.com)/i;
  const MEDIA_URL_RE = /\.(?:png|jpe?g|webp|gif|avif|mp4|webm|mov|m4v|m3u8)(?:[?#]|$)/i;
  const MAX_REASONABLE_CREDIT_BURN = 3000;
  const GENERATE_INTENT_WINDOW_MS = 30000;
  const ENDPOINT_PROBE_CANDIDATES = [
    { label: 'trade', path: '/api/account/trade?page=1&pageSize=1' },
    { label: 'asset', path: '/api/task/status?taskId=__rmw_capture_probe__' },
  ];
  let recentGenerateIntentUntil = 0;
  let lastGoogleOauthPopupRecoveryAt = 0;
  let rawFetch = null;
  const blobSourceUrls = new WeakMap();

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

  function parseJson(text) {
    if (!text) return null;
    try {
      return JSON.parse(text);
    } catch {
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

  function isGoogleOauthUrl(value = '') {
    try {
      const url = new URL(`${value || ''}`, location.href);
      return url.hostname === 'accounts.google.com'
        && (
          /oauth|signin|identifier|servicelogin/i.test(url.pathname)
          || /client_id|redirect_uri|oauth/i.test(url.search)
        );
    } catch {
      return /^https:\/\/accounts\.google\.com\//i.test(`${value || ''}`);
    }
  }

  function postGoogleOauthPopupBlocked(url, target = '', features = '') {
    const now = Date.now();
    if (!isGoogleOauthUrl(url)) return;
    if (now - lastGoogleOauthPopupRecoveryAt < 10000) return;
    lastGoogleOauthPopupRecoveryAt = now;
    try {
      window.postMessage({
        source: SOURCE,
        type: 'KLING_GOOGLE_OAUTH_POPUP_BLOCKED',
        payload: {
          url: `${url || ''}`.slice(0, 4000),
          target: `${target || ''}`.slice(0, 200),
          features: `${features || ''}`.slice(0, 500),
          capturedAt: now,
        },
      }, location.origin);
    } catch {}
  }

  function isLikelyMediaResponse(url = '', contentType = '') {
    return MEDIA_URL_RE.test(url)
      || /^image\//i.test(contentType)
      || /^video\//i.test(contentType)
      || /application\/(?:octet-stream|x-mpegurl|vnd\.apple\.mpegurl)/i.test(contentType);
  }

  function rememberBlobSource(blob, sourceUrl = '') {
    if (!blob || typeof blob !== 'object') return;
    const normalizedSourceUrl = normalizeMediaAssetUrl(sourceUrl);
    if (!/^https?:\/\//i.test(normalizedSourceUrl)) return;
    try {
      blobSourceUrls.set(blob, normalizedSourceUrl);
    } catch {}
  }

  function postBlobSourceMapping(blobUrl = '', sourceUrl = '') {
    const normalizedBlobUrl = `${blobUrl || ''}`.trim();
    const normalizedSourceUrl = normalizeMediaAssetUrl(sourceUrl);
    if (!/^blob:/i.test(normalizedBlobUrl) || !/^https?:\/\//i.test(normalizedSourceUrl)) return;
    try {
      window.postMessage({
        source: SOURCE,
        type: 'KLING_BLOB_MEDIA_SOURCE',
        payload: {
          blobUrl: normalizedBlobUrl,
          sourceUrl: normalizedSourceUrl,
          assetType: inferMediaType(normalizedSourceUrl),
          capturedAt: Date.now(),
        },
      }, location.origin);
    } catch {}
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

  try {
    const originalCreateObjectURL = URL?.createObjectURL;
    if (typeof originalCreateObjectURL === 'function') {
      URL.createObjectURL = function rmwKlingCreateObjectURL(value) {
        const blobUrl = originalCreateObjectURL.apply(this, arguments);
        try {
          const sourceUrl = blobSourceUrls.get(value);
          if (sourceUrl) postBlobSourceMapping(blobUrl, sourceUrl);
        } catch {}
        return blobUrl;
      };
    }
  } catch {}

  try {
    const originalResponseBlob = Response?.prototype?.blob;
    if (typeof originalResponseBlob === 'function') {
      Response.prototype.blob = function rmwKlingResponseBlob() {
        const responseUrl = normalizeUrl(this?.url || '');
        const contentType = `${this?.headers?.get?.('content-type') || ''}`;
        return originalResponseBlob.apply(this, arguments).then((blob) => {
          if (isLikelyMediaResponse(responseUrl, contentType)) {
            rememberBlobSource(blob, responseUrl);
          }
          return blob;
        });
      };
    }
  } catch {}

  function shouldInspect(url, requestText) {
    if (!URL_RE.test(url)) return false;
    if (WALLET_URL_RE.test(url) && Date.now() <= recentGenerateIntentUntil) return true;
    if (EXCLUDED_URL_RE.test(url)) return false;
    const haystack = `${url}\n${requestText || ''}`;
    return GENERATION_URL_RE.test(haystack);
  }

  function isObject(value) {
    return value && typeof value === 'object' && !Array.isArray(value);
  }

  function walk(value, visitor, depth = 0, seen = new Set()) {
    if (depth > 8 || value == null || typeof value !== 'object') return undefined;
    if (seen.has(value)) return undefined;
    seen.add(value);

    if (Array.isArray(value)) {
      for (const item of value.slice(0, 80)) {
        const found = walk(item, visitor, depth + 1, seen);
        if (found !== undefined) return found;
      }
      return undefined;
    }

    for (const [key, item] of Object.entries(value)) {
      const found = visitor(key, item, value);
      if (found !== undefined) return found;
      const nested = walk(item, visitor, depth + 1, seen);
      if (nested !== undefined) return nested;
    }
    return undefined;
  }

  function walkAll(value, visitor, depth = 0, seen = new Set()) {
    if (depth > 8 || value == null || typeof value !== 'object') return;
    if (seen.has(value)) return;
    seen.add(value);

    if (Array.isArray(value)) {
      for (const item of value.slice(0, 120)) {
        walkAll(item, visitor, depth + 1, seen);
      }
      return;
    }

    for (const [key, item] of Object.entries(value)) {
      visitor(key, item, value);
      if (item && typeof item === 'object') {
        walkAll(item, visitor, depth + 1, seen);
      }
    }
  }

  function pickString(value, matcher) {
    const direct = walk(value, (key, item) => {
      if (!matcher.test(key)) return undefined;
      if (typeof item === 'string' || typeof item === 'number') {
        const text = `${item}`.trim();
        return text || undefined;
      }
      return undefined;
    });
    return direct || '';
  }

  function pickContextualId(value) {
    return walk(value, (key, item, parent) => {
      if (!/^id$/i.test(key)) return undefined;
      const parentKeys = isObject(parent) ? Object.keys(parent).join('_') : '';
      if (!/(generation|generate|task|job|work)/i.test(parentKeys)) return undefined;
      if (typeof item === 'string' || typeof item === 'number') {
        const text = `${item}`.trim();
        return text || undefined;
      }
      return undefined;
    }) || '';
  }

  function normalizeIdentifierValue(value) {
    const text = `${value || ''}`.trim();
    if (!text || text.length > 220) return '';
    if (/^(true|false|null|undefined|nan)$/i.test(text)) return '';
    if (/^\d{1,3}$/.test(text)) return '';
    return text;
  }

  function classifyIdentifierKey(key) {
    const normalized = `${key || ''}`.replace(/[^a-z0-9]/gi, '').toLowerCase();
    if (!normalized) return '';
    if (normalized === 'task' || normalized === 'taskid') return 'task_id';
    if (normalized === 'job' || normalized === 'jobid') return 'job_id';
    if (normalized === 'generation' || normalized === 'generationid' || normalized === 'generateid') return 'generation_id';
    if (normalized === 'workflow' || normalized === 'workflowid') return 'workflow_id';
    if (normalized === 'creation' || normalized === 'creationid') return 'creation_id';
    if (normalized === 'requestid' || normalized === 'request' || normalized === 'reqid') return 'request_id';
    if (normalized === 'traceid' || normalized === 'trace' || normalized === 'logid' || normalized === 'xrequestid') return 'trace_id';
    return '';
  }

  function collectIdentifierCandidatesFromObject(value, origin) {
    const candidates = [];
    const seen = new Set();
    walkAll(value, (key, item, parent) => {
      const kind = classifyIdentifierKey(key);
      const parentKeys = isObject(parent) ? Object.keys(parent).join('_') : '';
      const contextualKind = !kind && /^id$/i.test(key) && /(generation|generate|task|job|workflow|work|creation)/i.test(parentKeys)
        ? 'contextual_id'
        : '';
      const idKind = kind || contextualKind;
      if (!idKind) return;
      if (typeof item !== 'string' && typeof item !== 'number') return;
      const valueText = normalizeIdentifierValue(item);
      if (!valueText) return;
      const candidateKey = `${idKind}|${valueText}|${origin}`;
      if (seen.has(candidateKey)) return;
      seen.add(candidateKey);
      candidates.push({
        key,
        kind: idKind,
        value: valueText,
        origin,
      });
    });
    return candidates;
  }

  function collectIdentifierCandidatesFromText(text, origin) {
    const candidates = [];
    const seen = new Set();
    const sourceText = `${text || ''}`.slice(0, MAX_TEXT_LENGTH);
    const pattern = /["']?\b(task(?:_id)?|job(?:_id)?|generation(?:_id)?|generate_id|workflow(?:_id)?|creation(?:_id)?|request_id|req_id|trace_id|log_id|x_request_id)\b["']?\s*[:=]\s*["']?([A-Za-z0-9._:-]{4,220})/gi;
    let match = pattern.exec(sourceText);
    while (match) {
      const kind = classifyIdentifierKey(match[1]);
      const valueText = normalizeIdentifierValue(match[2]);
      const candidateKey = `${kind}|${valueText}|${origin}`;
      if (kind && valueText && !seen.has(candidateKey)) {
        seen.add(candidateKey);
        candidates.push({
          key: match[1],
          kind,
          value: valueText,
          origin,
        });
      }
      match = pattern.exec(sourceText);
    }
    return candidates;
  }

  function identifierPriority(candidate) {
    const originScore = /response|websocket|eventsource/i.test(candidate?.origin || '') ? 0 : 20;
    const kind = `${candidate?.kind || ''}`;
    const kindScore = {
      task_id: 0,
      job_id: 1,
      generation_id: 2,
      workflow_id: 3,
      creation_id: 4,
      contextual_id: 5,
      request_id: 8,
      trace_id: 9,
    }[kind] ?? 12;
    return originScore + kindScore;
  }

  function collectIdentifierCandidates({ responseJson, requestJson, responseText, requestText, urlText }) {
    const merged = [
      ...collectIdentifierCandidatesFromObject(responseJson, 'response_json'),
      ...collectIdentifierCandidatesFromObject(requestJson, 'request_json'),
      ...collectIdentifierCandidatesFromText(responseText, 'response_text'),
      ...collectIdentifierCandidatesFromText(requestText, 'request_text'),
      ...collectIdentifierCandidatesFromText(urlText, 'url'),
    ];
    const byKey = new Map();
    for (const candidate of merged) {
      const key = `${candidate.kind}|${candidate.value}`;
      const existing = byKey.get(key);
      if (!existing || identifierPriority(candidate) < identifierPriority(existing)) {
        byKey.set(key, candidate);
      }
    }
    return Array.from(byKey.values())
      .sort((left, right) => identifierPriority(left) - identifierPriority(right))
      .slice(0, 12);
  }

  // Which Kling API a captured media item came from (path only - the query
  // carries signed tokens), so a wrongly attached video can be traced to its
  // response.
  function urlPathOnly(url) {
    try { return new URL(url, location.href).pathname.slice(0, 200); } catch { return ''; }
  }

  // Distinct task ids a response (or one item of it) names - more than one
  // means it describes several generations.
  function countResponseTaskIds(json, text = '') {
    const ids = new Set();
    for (const candidate of [
      ...collectIdentifierCandidatesFromObject(json, 'response_json'),
      ...collectIdentifierCandidatesFromText(text, 'response_text'),
    ]) {
      if (candidate.kind === 'task_id') ids.add(candidate.value);
    }
    return ids.size;
  }

  function selectPrimaryKlingTaskId(candidates) {
    return candidates.find((candidate) => /^(task_id|job_id|generation_id|workflow_id|creation_id|contextual_id)$/.test(candidate.kind))
      || candidates[0]
      || null;
  }

  function pickNumber(value, matcher, options = {}) {
    const excludeMatcher = options.excludeMatcher || /^(balance|current|remaining|remain|total|available|obtained|purchase|quota|limit|package|price|pricing|wallet)$/i;
    const direct = walk(value, (key, item, parent) => {
      if (!matcher.test(key)) return undefined;
      const parentKeys = isObject(parent) ? Object.keys(parent).join('_') : '';
      if (excludeMatcher.test(key) || excludeMatcher.test(parentKeys)) return undefined;
      if (typeof item === 'number' && Number.isFinite(item)) return item;
      if (typeof item === 'string' && /^-?\d+(?:\.\d+)?$/.test(item.trim())) return Number(item);
      return undefined;
    });
    return Number.isFinite(direct) ? direct : null;
  }

  function normalizeCreditValue(value) {
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed > 0 && parsed <= MAX_REASONABLE_CREDIT_BURN
      ? parsed
      : null;
  }

  function normalizeTradeCreditAmount(value) {
    const parsed = Number(value);
    if (!Number.isFinite(parsed) || parsed >= 0) return null;
    const absolute = Math.abs(parsed);
    const scaled = absolute >= 100 && absolute % 100 === 0
      ? absolute / 100
      : absolute;
    return Number.isInteger(scaled) && scaled > 0 && scaled <= MAX_REASONABLE_CREDIT_BURN
      ? scaled
      : null;
  }

  function normalizeWalletBalanceValue(value) {
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed >= 0 && parsed <= 1000000
      ? parsed
      : null;
  }

  function pickWalletBalance(value) {
    return walk(value, (key, item, parent) => {
      if (!/^(balance|current_?credits?|remaining_?credits?|remain_?credits?|available_?credits?|credits?|credit_?balance|wallet_?balance)$/i.test(key)) {
        return undefined;
      }
      const parentKeys = isObject(parent) ? Object.keys(parent).join('_') : '';
      if (/(used|consume|consumed|cost|price|pricing|package|total_spent|history)/i.test(`${key}_${parentKeys}`)) {
        return undefined;
      }
      const normalized = normalizeWalletBalanceValue(item);
      return normalized != null ? normalized : undefined;
    });
  }

  function pickOwnText(object, names) {
    if (!isObject(object)) return '';
    for (const name of names) {
      if (!Object.prototype.hasOwnProperty.call(object, name)) continue;
      const value = object[name];
      if (typeof value === 'string' || typeof value === 'number') {
        const text = `${value}`.trim();
        if (text) return text;
      }
    }
    return '';
  }

  function pickNamedValue(object, names) {
    const direct = pickOwnText(object, names);
    if (direct) return direct;
    const targetNames = new Set(names.map((name) => `${name}`.trim().toLowerCase()));
    let found = '';
    walkAll(object, (key, item, parent) => {
      if (found || !isObject(parent)) return;
      if (!/^(name|key|field|label)$/i.test(key)) return;
      const nameText = `${item || ''}`.trim().toLowerCase();
      if (!targetNames.has(nameText)) return;
      const value = parent.value ?? parent.val ?? parent.text ?? parent.content;
      if (typeof value === 'string' || typeof value === 'number') {
        found = `${value}`.trim();
      }
    });
    return found;
  }

  function parseEmbeddedJsonObject(value) {
    if (typeof value !== 'string') return null;
    const text = value.trim();
    if (!/^[\[{]/.test(text) || text.length > MAX_TEXT_LENGTH) return null;
    return parseJson(text);
  }

  function describeValueShape(value) {
    if (Array.isArray(value)) return `array(${value.length})`;
    if (isObject(value)) return `object(${Object.keys(value).slice(0, 6).join('|')})`;
    return typeof value;
  }

  function collectPaginatedAssetItems(value) {
    const items = [];
    const seen = new Set();
    const pushItem = (item) => {
      if (!isObject(item)) return;
      if (seen.has(item)) return;
      seen.add(item);
      items.push(item);
    };
    const visit = (node, depth = 0) => {
      if (depth > 7 || node == null || typeof node !== 'object') return;
      if (Array.isArray(node)) {
        for (const item of node.slice(0, 500)) {
          if (isObject(item)) pushItem(item);
          visit(item, depth + 1);
        }
        return;
      }
      if (!isObject(node)) return;
      for (const key of [
        'history',
        'list',
        'records',
        'items',
        'works',
        'data',
        'result',
        'results',
        'rows',
        'pageData',
        'page_data',
      ]) {
        if (Object.prototype.hasOwnProperty.call(node, key)) {
          visit(node[key], depth + 1);
        }
      }
    };
    visit(value);
    return items;
  }

  // Kling 4.0 (/api/creation/assets/creation-materials) nests each generation
  // as { materialType, work: { taskId, createTime, type, resource, cover,
  // firstFrame, taskInfo: { inputs: [...] } } }. The finished output lives only
  // in work.resource/cover/firstFrame; taskInfo.inputs are the user's
  // reference uploads and must not be mistaken for outputs.
  function getKlingCreationMaterialWork(item) {
    return isObject(item?.work) && (isObject(item.work.resource) || isObject(item.work.taskInfo))
      ? item.work
      : null;
  }

  function stripKlingCreationMaterialInputs(item) {
    const work = getKlingCreationMaterialWork(item);
    if (!work || !isObject(work.taskInfo)) return item;
    const { inputs: _inputs, ...taskInfoWithoutInputs } = work.taskInfo;
    return { ...item, work: { ...work, taskInfo: taskInfoWithoutInputs } };
  }

  function collectKlingWorksOutputAssets(item) {
    const creationWork = getKlingCreationMaterialWork(item);
    if (creationWork) {
      const outputs = ['resource', 'cover', 'firstFrame']
        .map((key) => creationWork[key])
        .filter(isObject);
      return collectMediaAssetsFromPayload(...outputs).map((asset) => ({
        ...asset,
        assetType: creationWork.contentType === 'video' && asset.url === creationWork.resource?.resource
          ? 'video'
          : asset.assetType,
        assetRole: 'output',
        source: asset.source === 'json' ? 'asset_history_works' : asset.source,
      }));
    }
    const roots = [];
    if (Array.isArray(item?.works)) roots.push(...item.works);
    if (Array.isArray(item?.workList)) roots.push(...item.workList);
    if (Array.isArray(item?.resources)) roots.push(...item.resources);
    if (Array.isArray(item?.materials)) roots.push(...item.materials);
    if (isObject(item?.work)) roots.push(item.work);
    if (isObject(item?.resource)) roots.push(item.resource);
    if (isObject(item?.result)) roots.push(item.result);
    if (!roots.length) return [];
    return collectMediaAssetsFromPayload(...roots)
      .map((asset) => ({
        ...asset,
        assetRole: 'output',
        source: asset.source === 'json' ? 'asset_history_works' : asset.source,
      }));
  }

  function pickNestedTaskId(object) {
    const direct = normalizeIdentifierValue(pickOwnText(object, [
      'taskId',
      'task_id',
      'taskID',
      'jobId',
      'job_id',
      'generationId',
      'generation_id',
    ]));
    if (direct) return direct;
    const nestedTask = isObject(object?.task)
      ? normalizeIdentifierValue(pickOwnText(object.task, ['taskId', 'task_id', 'id']))
      : '';
    if (nestedTask) return nestedTask;
    return walk(object, (key, item, parent) => {
      if (/^(taskId|task_id|taskID|jobId|job_id|generationId|generation_id)$/i.test(key)) {
        const normalized = normalizeIdentifierValue(item);
        return normalized || undefined;
      }
      return undefined;
    }) || '';
  }

  function pickNestedWorkId(object) {
    const direct = normalizeIdentifierValue(pickOwnText(object, [
      'workId',
      'work_id',
      'worksId',
      'assetId',
      'asset_id',
    ]));
    if (direct) return direct;
    const nestedWork = isObject(object?.work)
      ? normalizeIdentifierValue(pickOwnText(object.work, ['workId', 'work_id', 'id']))
      : '';
    if (nestedWork) return nestedWork;
    return walk(object, (key, item, parent) => {
      if (!/^(workId|work_id|worksId|assetId|asset_id|id)$/i.test(key)) return undefined;
      const parentKeys = isObject(parent) ? Object.keys(parent).join('_') : '';
      if (!/(work|asset|resource|material|result)/i.test(parentKeys)) return undefined;
      const normalized = normalizeIdentifierValue(item);
      return normalized || undefined;
    }) || '';
  }

  function pickNestedCreativeId(object) {
    const direct = normalizeIdentifierValue(pickOwnText(object, ['creativeId', 'creative_id']));
    if (direct) return direct;
    return walk(object, (key, item) => {
      if (!/^(creativeId|creative_id)$/i.test(key)) return undefined;
      const normalized = normalizeIdentifierValue(item);
      return normalized || undefined;
    }) || '';
  }

  // Every object in the response, including the ones that ARE list items.
  // walkAll() only hands its visitor values found under a key, so a ledger
  // row sitting directly in a list ({data: {list: [{taskId, amount}]}}) was
  // never looked at - no Kling ledger row had ever reached the dashboard
  // (0 corrected usage events, checked 2026-11-11).
  function visitEveryObject(value, visitor, depth = 0, seen = new Set()) {
    if (depth > 8 || value == null || typeof value !== 'object' || seen.has(value)) return;
    seen.add(value);
    if (Array.isArray(value)) {
      for (const item of value.slice(0, 200)) visitEveryObject(item, visitor, depth + 1, seen);
      return;
    }
    visitor(null, value);
    for (const item of Object.values(value)) {
      if (item && typeof item === 'object') visitEveryObject(item, visitor, depth + 1, seen);
    }
  }

  function collectTradeHistoryRows(value) {
    const rows = [];
    const seen = new Set();
    let candidateObjects = 0;
    const sampleKeys = [];
    visitEveryObject(value, (_key, item) => {
      if (rows.length >= 80 || !isObject(item)) return;
      candidateObjects += 1;
      if (sampleKeys.length < 5) {
        const keys = Object.keys(item).slice(0, 12).join(',');
        if (keys && !sampleKeys.includes(keys)) sampleKeys.push(keys);
      }
      const taskId = normalizeIdentifierValue(pickOwnText(item, ['taskId', 'task_id', 'taskID']));
      const amountText = pickOwnText(item, ['amount', 'points', 'point', 'creditAmount', 'credits']);
      const creditsBurned = normalizeTradeCreditAmount(amountText);
      if (!taskId || creditsBurned == null) return;
      const createTimeText = pickOwnText(item, ['createTime', 'createdAt', 'created_at', 'time', 'timestamp']);
      const key = `${taskId}|${amountText}|${createTimeText}`;
      if (seen.has(key)) return;
      seen.add(key);
      rows.push({
        taskId,
        amount: Number(amountText),
        creditsBurned,
        createTime: Number(createTimeText || 0) || null,
        taskType: pickOwnText(item, ['taskType', 'task_type', 'type']),
        // Ledger entry kind ("consume", "refund", ...): the dashboard counts only charges.
        kind: pickOwnText(item, ['type']),
        raw: {
          taskId,
          amount: Number(amountText),
          createTime: Number(createTimeText || 0) || null,
          taskType: pickOwnText(item, ['taskType', 'task_type', 'type']),
        },
      });
    });
    rows.parserDiagnostics = {
      candidateObjects,
      sampleKeys,
    };
    return rows;
  }

  function collectAssetHistoryRows(value) {
    const rows = [];
    const seen = new Set();
    let candidateObjects = 0;
    let objectsWithAnySignal = 0;
    const sampleKeys = [];
    const wrapperShapes = [];
    const paginatedItems = collectPaginatedAssetItems(value);
    const sourceItems = paginatedItems.length ? paginatedItems : (() => {
      const collected = [];
      walkAll(value, (_key, item) => {
        if (collected.length >= 500 || !isObject(item)) return;
        collected.push(item);
      });
      return collected;
    })();

    walkAll(value, (key, item, parent) => {
      if (wrapperShapes.length >= 8 || !isObject(parent)) return;
      if (!/^(history|list|records|items|works|data|result|results|rows|pageData|page_data)$/i.test(key)) return;
      const shape = `${key}:${describeValueShape(item)}`;
      if (!wrapperShapes.includes(shape)) wrapperShapes.push(shape);
    });

    for (const item of sourceItems) {
      if (rows.length >= 160 || !isObject(item)) continue;
      candidateObjects += 1;
      if (sampleKeys.length < 5) {
        const keys = Object.keys(item)
          .slice(0, 12)
          .join(',');
        if (keys && !sampleKeys.includes(keys)) sampleKeys.push(keys);
      }
      const embeddedRoots = [];
      for (const embeddedKey of [
        'arguments',
        'argument',
        'params',
        'param',
        'config',
        'payload',
        'extra',
        'extend',
        'detail',
      ]) {
        const parsed = parseEmbeddedJsonObject(item[embeddedKey]);
        if (parsed) embeddedRoots.push(parsed);
      }
      const creationWork = getKlingCreationMaterialWork(item);
      const roots = [stripKlingCreationMaterialInputs(item), ...embeddedRoots];
      // An item naming several tasks is a wrapper around other items (the
      // fallback above walks every nested object): its task id is just the
      // first one found inside, so the media of all of them must not be
      // pinned to it. Its children are rows of their own.
      const namesSeveralTasks = !creationWork && countResponseTaskIds(item) > 1;
      const mediaAssets = namesSeveralTasks ? [] : mergeMediaAssetLists(
        collectKlingWorksOutputAssets(item),
        creationWork
          ? []
          : collectMediaAssetsFromPayload(...roots).filter((asset) => asset.assetRole !== 'input')
      );
      const prompt = pickNamedValue(item, [
        'prompt',
        'text',
        'query',
        'positivePrompt',
        'positive_prompt',
        'inputPrompt',
        'input_prompt',
        'description',
        'desc',
      ]) || embeddedRoots.map((root) => pickNamedValue(root, [
        'prompt',
        'text',
        'query',
        'positivePrompt',
        'positive_prompt',
        'inputPrompt',
        'input_prompt',
      ])).find(Boolean) || '';
      const taskId = pickNestedTaskId(item);
      const workId = pickNestedWorkId(item)
        || normalizeIdentifierValue(pickOwnText(creationWork, ['workId', 'workItemId', 'materialId']));
      const creativeId = pickNestedCreativeId(item);
      const createTimeText = pickOwnText(creationWork, ['createTime', 'submitTime']) || pickNamedValue(item, [
        'createTime',
        'create_time',
        'createdAt',
        'created_at',
        'ctime',
        'time',
        'timestamp',
        'submitTime',
        'submit_time',
        'finishTime',
        'finish_time',
      ]);
      const showPriceText = pickNamedValue(item, ['showPrice', 'show_price', 'price', 'credits', 'amount', 'cost']);
      const taskType = pickOwnText(creationWork, ['type'])
        || pickOwnText(creationWork?.taskInfo, ['type'])
        || pickNamedValue(item, ['taskType', 'task_type', 'type', 'scene', 'mode']);
      if (taskId || workId || creativeId || prompt || mediaAssets.length || createTimeText || showPriceText) {
        objectsWithAnySignal += 1;
      }
      if (!taskId && !prompt && !mediaAssets.length && !createTimeText && !showPriceText && !taskType) continue;
      const key = `${taskId || workId}|${createTimeText}|${prompt.slice(0, 120)}|${mediaAssets.map((asset) => asset.url).join(',')}`;
      if (seen.has(key)) continue;
      seen.add(key);
      rows.push({
        taskId,
        workId,
        creativeId,
        prompt: prompt.slice(0, 4000),
        createTime: Number(createTimeText || 0) || null,
        showPrice: showPriceText,
        taskType,
        mediaAssets,
      });
    }
    rows.parserDiagnostics = {
      candidateObjects,
      objectsWithAnySignal,
      sampleKeys,
      wrapperShapes,
      paginatedItems: paginatedItems.length,
    };
    return rows;
  }

  function pickCreditValue(value, matcher) {
    return normalizeCreditValue(pickNumber(value, matcher));
  }

  function pickFirstTextMatch(text, matcher) {
    const match = `${text || ''}`.match(matcher);
    return match ? `${match[1] || match[0]}`.trim() : '';
  }

  function inferMediaType(value, key = '') {
    const haystack = `${key || ''}\n${value || ''}`.toLowerCase();
    if (/\.(mp4|webm|mov|m4v|m3u8)(?:[?#]|$)/i.test(haystack) || /\b(video|mp4|m3u8|playurl|video_url|videourl)\b/i.test(haystack)) return 'video';
    if (/\.(png|jpe?g|webp|gif|avif)(?:[?#]|$)/i.test(haystack) || /\b(image|img|cover|thumbnail|poster|coverurl|cover_url)\b/i.test(haystack)) return 'image';
    return 'media';
  }

  function inferMediaRole(value, key = '', source = '') {
    const normalizedSource = `${source || ''}`.trim().toLowerCase();
    const haystack = `${key || ''}\n${value || ''}`.toLowerCase();
    if (normalizedSource === 'dom' || /^blob:/i.test(`${value || ''}`)) return 'output';
    if (/\b(input|reference|ref|origin|source|start|end|first|last|init|mask|image_url|imageurl)\b/.test(haystack)) {
      return 'input';
    }
    if (/\b(output|result|generated|final|download|resource|works?|task|video_url|videourl|cover|poster|thumbnail)\b/.test(haystack)) {
      return 'output';
    }
    return 'output';
  }

  function isInternalKlingPreviewAsset(value = '', key = '') {
    const url = `${value || ''}`.trim().toLowerCase();
    const normalizedKey = `${key || ''}`.trim().toLowerCase();
    if (!url) return false;
    if (/\.origin(?:[?#]|$)/i.test(url)) return false;
    // Tiny renditions are thumbnail chips (e.g. the 64x64 reference image in
    // the prompt box), never an output - same rule as content-kling.js.
    const sizeMatch = url.match(/^https?:\/\/[^/]*(?:klingai\.com|kling\.ai)\/kimg\/[^?#]+:(\d+)x(\d+)\.webp(?:[?#]|$)/i);
    if (sizeMatch && Math.max(Number(sizeMatch[1]), Number(sizeMatch[2])) <= 160) return true;
    if (/^https?:\/\/[^/]*(?:klingai\.com|kling\.ai)\/kimg\/[^?#]*(?:loading|placeholder|empty|default|sample|example)[^?#]*\.webp(?:[?#]|$)/i.test(url)) return true;
    if (/^https?:\/\/[^/]*(?:klingai\.com|kling\.ai)\/kos\/[^?#]*\/kling-web[-/][^?#]*\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#]|$)/i.test(url)) return true;
    if (/^https?:\/\/[^/]*(?:klingai\.com|kling\.ai)\/kos\/[^?#]*\/kling-web\/assets\/[^?#]*\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#]|$)/i.test(url)) return true;
    if (/\/(?:assets?|static|web-assets?|kling-web)\/[^?#]*(?:logo|icon|sprite|placeholder|loading|empty|default|avatar|badge|watermark|ui|guide|tutorial|sample|example)[^/]*(?:\.(?:png|jpe?g|webp|gif|avif|svg))?(?:[?#]|$)/i.test(url)) return true;
    if (/\b(?:logo|icon|sprite|placeholder|loading|empty|default|avatar|badge|watermark|ui|guide|tutorial|sample|example|template)\b/i.test(normalizedKey)) return true;
    if (!/\.webp(?:[?#]|$)/i.test(url)) return false;
    if (/\borigin\b/.test(normalizedKey)) return false;
    if (/(omni-stream-loading|stream-loading|loading|placeholder|empty|default|sample|example)/i.test(url)) return true;
    return false;
  }

  function normalizeMediaAssetUrl(value) {
    const text = `${value || ''}`.trim();
    if (!text || text.length > 4000) return '';
    if (/^data:/i.test(text)) return '';
    if (/^(https?:|blob:)/i.test(text)) {
      try {
        return text.startsWith('blob:') ? text : new URL(text, location.href).href;
      } catch {
        return text;
      }
    }
    if (/^\/\//.test(text)) return `${location.protocol}${text}`;
    if ((MEDIA_URL_RE.test(text) || /\/(?:kimg|kos|bs2|material|resource|upload)\//i.test(text)) && /^\/[^/]/.test(text)) {
      try {
        return new URL(text, location.href).href;
      } catch {}
    }
    return '';
  }

  function collectMediaAssetsFromPayload(...roots) {
    const assets = [];
    const seen = new Set();
    const addAsset = (url, key = '', source = 'payload') => {
      const normalizedUrl = normalizeMediaAssetUrl(url);
      if (!normalizedUrl || seen.has(normalizedUrl)) return;
      if (isInternalKlingPreviewAsset(normalizedUrl, key)) return;
      const keyLooksMedia = /(url|uri|src|download|resource|asset|image|img|video|cover|thumbnail|poster|watermark|origin|result|media)/i.test(key);
      if (!keyLooksMedia && !MEDIA_URL_RE.test(normalizedUrl) && !/^blob:/i.test(normalizedUrl)) return;
      seen.add(normalizedUrl);
      assets.push({
        assetType: inferMediaType(normalizedUrl, key),
        assetRole: inferMediaRole(normalizedUrl, key, source),
        source,
        url: normalizedUrl,
        key: `${key || ''}`.slice(0, 120),
      });
    };

    for (const root of roots) {
      if (typeof root === 'string') {
        const matches = root.match(/(?:https?:\/\/|blob:)[^\s"'<>\\]+/gi) || [];
        for (const match of matches) addAsset(match, 'text', 'text');
        continue;
      }
      if (!root || typeof root !== 'object') continue;
      walkAll(root, (key, item) => {
        if (assets.length >= MAX_MEDIA_ASSETS) return;
        if (typeof item === 'string') addAsset(item, key, 'json');
      });
    }

    return assets.slice(0, MAX_MEDIA_ASSETS);
  }

  function mergeMediaAssetLists(...assetLists) {
    const merged = [];
    const seen = new Set();
    for (const list of assetLists) {
      for (const asset of Array.isArray(list) ? list : []) {
        const url = `${asset?.url || ''}`.trim();
        if (!url || seen.has(url)) continue;
        seen.add(url);
        merged.push(asset);
        if (merged.length >= MAX_MEDIA_ASSETS) return merged;
      }
    }
    return merged;
  }

  function markMediaAssetsAsRequestInputs(assets) {
    return (Array.isArray(assets) ? assets : []).map((asset) => ({
      ...asset,
      assetRole: 'input',
      source: asset?.source === 'json'
        ? 'request_payload'
        : (asset?.source === 'text' ? 'request_text' : asset?.source),
    }));
  }

  function inferGenerationModeFromTelemetry(text) {
    const normalized = `${text || ''}`;
    if (/\bmnu[_-]?img[_-]?aiweb\b/i.test(normalized)) {
      return 'image';
    }
    if (/\bmnu[_-]?video[_-]?aiweb\b/i.test(normalized)) {
      return 'video';
    }
    if (/\bvideo\s*\d+(?:\.\d+)?\b/i.test(normalized) || /\b(image[_-]?to[_-]?video|text[_-]?to[_-]?video|video_generation)\b/i.test(normalized)) {
      return 'video';
    }
    if (/\bimage\s*\d+(?:\.\d+)?\b/i.test(normalized) || /\b(image_generation|text[_-]?to[_-]?image|image[_-]?to[_-]?image|strengthen)\b/i.test(normalized)) {
      return 'image';
    }
    if (/\bavatar\b/i.test(normalized) || /\b(lip[_-]?sync|talking[_-]?avatar|digital[_-]?human)\b/i.test(normalized)) {
      return 'avatar';
    }
    if (/\bmotion\s*control\b/i.test(normalized) || /\b(pose[_-]?tracking|trajectory|camera[_-]?motion|motion[_-]?brush)\b/i.test(normalized)) {
      return 'motion-control';
    }
    return '';
  }

  function extractModelLabelFromTelemetry(text) {
    return pickFirstTextMatch(text, /\b(video\s*\d+(?:\.\d+)?\s*(?:turbo|master|pro)?)/i)
      || pickFirstTextMatch(text, /\b(image\s*\d+(?:\.\d+)?(?:\s*[a-z][a-z0-9-]*)?)/i)
      || pickFirstTextMatch(text, /\b(motion\s*control\s*(?:turbo|master|pro)?)/i)
      || pickFirstTextMatch(text, /\b(avatar\s*(?:basic|pro|realistic)?)/i);
  }

  function normalizeDurationLabel(value, text = '') {
    const raw = `${value || ''}`.trim();
    if (/^\d+\s*s$/i.test(raw)) return raw.replace(/\s+/g, '');
    if (/^\d+$/.test(raw)) return `${raw}s`;
    return pickFirstTextMatch(text, /\b(\d+\s*s)\b/i).replace(/\s+/g, '');
  }

  function normalizeResolutionLabel(value, text = '') {
    const raw = `${value || ''}`.trim();
    if (/^(360p|540p|720p|1080p|2k|4k)$/i.test(raw)) return raw;
    return pickFirstTextMatch(text, /\b(360p|540p|720p|1080p|2k|4k)\b/i);
  }

  function extractOutputCountFromTelemetry(text) {
    const match = `${text || ''}`.match(/\b(?:360p|540p|720p|1080p|2k|4k)\b\s*[·|/,-]\s*\d+\s*s\s*[·|/,-]\s*(\d+)\b/i)
      || `${text || ''}`.match(/\bnumber\s+of\s+outputs?\s*(\d+)\b/i)
      || `${text || ''}`.match(/\boutputs?\s*[:=-]?\s*(\d+)\b/i);
    const parsed = Number(match?.[1]);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  }

  function makeHash(value) {
    let hash = 2166136261;
    const text = `${value || ''}`;
    for (let index = 0; index < text.length; index += 1) {
      hash ^= text.charCodeAt(index);
      hash = Math.imul(hash, 16777619);
    }
    return (hash >>> 0).toString(36);
  }

  function normalizeLifecycleStatus(value, creditsUsed) {
    const normalized = `${value || ''}`.trim().toLowerCase();
    if (/(fail|error|cancel|reject)/.test(normalized)) return 'failed';
    if (/(complete|success|finish|done|settle)/.test(normalized)) return 'settled';
    if (creditsUsed != null) return 'settled';
    if (/(process|running|render|start|progress)/.test(normalized)) return 'processing';
    if (/(queue|wait|pending)/.test(normalized)) return 'queued';
    if (/(submit|create|init|received)/.test(normalized)) return 'submitted';
    return normalized || '';
  }

  function extractTelemetry(payload) {
    const responseJson = payload.responseJson;
    const requestJson = payload.requestJson;
    const merged = isObject(responseJson) ? responseJson : {};
    const requestObject = isObject(requestJson) ? requestJson : {};
    const responseText = payload.responseText || '';
    const requestText = payload.requestText || '';

    const urlText = payload.url || '';
    const telemetryText = `${urlText}\n${requestText}\n${responseText}`;
    const identifierCandidates = collectIdentifierCandidates({
      responseJson,
      requestJson,
      responseText,
      requestText,
      urlText,
    });
    const selectedIdentifier = selectPrimaryKlingTaskId(identifierCandidates);
    const klingTaskId = selectedIdentifier?.value || '';
    const generationId = pickString(merged, /^(generation_?id|generate_?id|task_?id|job_?id|workflow_?id|creation_?id)$/i)
      || pickString(requestObject, /^(generation_?id|generate_?id|task_?id|job_?id)$/i)
      || (selectedIdentifier && /^(task_id|job_id|generation_id|workflow_id|creation_id|contextual_id)$/.test(selectedIdentifier.kind) ? selectedIdentifier.value : '')
      || pickContextualId(merged)
      || pickContextualId(requestObject);
    const requestId = pickString(merged, /^(request_?id|trace_?id|log_?id|req_?id|x_?request_?id)$/i)
      || pickString(requestObject, /^(request_?id|trace_?id|req_?id|x_?request_?id)$/i)
      || (selectedIdentifier && /^(request_id|trace_id)$/.test(selectedIdentifier.kind) ? selectedIdentifier.value : '');
    const creditsUsed = pickCreditValue(
      merged,
      /^(credits?_?used|credit_?used|consume_?credits?|consumed_?credits?|cost_?credits?|credit_?cost|actual_?credits?|credits?_?burned|burned_?credits?)$/i
    );
    const expectedCredits = pickCreditValue(
      requestObject,
      /^(expected_?credits?|credits?_?cost|credit_?cost|consume_?credits?|cost|credit|credits?)$/i
    ) || normalizeCreditValue(pickFirstTextMatch(telemetryText, /\b(\d+)\s*credits?\b/i));
    const rawGenerationMode = pickString(merged, /^(mode|generation_?mode|task_?type|scenario|type)$/i)
      || pickString(requestObject, /^(mode|generation_?mode|task_?type|scenario|type)$/i)
      || inferGenerationModeFromTelemetry(telemetryText);
    const generationMode = inferGenerationModeFromTelemetry(rawGenerationMode) || rawGenerationMode;
    const modelLabel = pickString(merged, /^(model|model_?name|model_?label|model_?version|model_?type|scene)$/i)
      || pickString(requestObject, /^(model|model_?name|model_?label|model_?version|model_?type|scene)$/i)
      || extractModelLabelFromTelemetry(telemetryText);
    const rawDurationLabel = pickString(merged, /^(duration|duration_?label|video_?duration|seconds|second|duration_?seconds)$/i)
      || pickString(requestObject, /^(duration|duration_?label|video_?duration|seconds|second|duration_?seconds)$/i);
    const rawResolutionLabel = pickString(merged, /^(resolution|resolution_?label|quality|video_?quality)$/i)
      || pickString(requestObject, /^(resolution|resolution_?label|quality|video_?quality)$/i);
    const durationLabel = normalizeDurationLabel(rawDurationLabel, telemetryText);
    const resolutionLabel = normalizeResolutionLabel(rawResolutionLabel, telemetryText);
    const outputCount = pickNumber(requestObject, /^(output_?count|outputs?|n|num|count)$/i, { excludeMatcher: /^(balance|current|remaining|remain|total|available|obtained|purchase|quota|limit|package|price|pricing|wallet)$/i })
      || extractOutputCountFromTelemetry(telemetryText);
    const nativeAudioEnabled = /\bnative\s+audio\b/i.test(telemetryText)
      || Boolean(pickString(requestObject, /^(native_?audio|audio_?native|with_?audio)$/i));
    const multiShotEnabled = /\bmulti-?shot\b/i.test(telemetryText)
      || Boolean(pickString(requestObject, /^(multi_?shot|multi_?image)$/i));
    const promptText = pickString(requestObject, /^(prompt|text|query|positive_?prompt)$/i);
    // A response naming several tasks (a status poll or feed of the shared
    // account) carries several people's videos, and nothing here says which
    // is whose. Attaching all of them to the one task picked above put other
    // users' videos - and so the wrong prompt/owner - on a generation (seen
    // 2026-10-21: 108 of the last 400 Kling records held 3-5 output videos).
    // Per-task outputs come from the asset-history rows instead, which pair
    // each task with its own work.
    const mediaAssets = mergeMediaAssetLists(
      markMediaAssetsAsRequestInputs(collectMediaAssetsFromPayload(requestObject, requestText)),
      countResponseTaskIds(responseJson, responseText) > 1 ? [] : collectMediaAssetsFromPayload(merged, responseText)
    ).map((asset) => ({ ...asset, fromPath: urlPathOnly(payload.url) }));
    const status = normalizeLifecycleStatus(
      pickString(merged, /^(status|state|task_?status|stage|phase|event|event_?type)$/i),
      creditsUsed
    );
    const isCompleted = status === 'settled';
    const isCreditBurnReasonable = creditsUsed != null;

    const fingerprint = makeHash([
      payload.method,
      payload.url,
      generationId,
      requestId,
      requestText.slice(0, 4000),
      responseText.slice(0, 4000),
    ].join('\n'));

    return {
      externalEventId: generationId || requestId || `net_${fingerprint}`,
      klingTaskId,
      identifierCandidates,
      identifierChannel: payload.transport || payload.source || selectedIdentifier?.origin || '',
      identifierSource: selectedIdentifier?.origin || '',
      identifierKind: selectedIdentifier?.kind || '',
      ownershipConfidence: selectedIdentifier && /^(task_id|job_id|generation_id|workflow_id|creation_id|contextual_id)$/.test(selectedIdentifier.kind)
        ? 0.99
        : (selectedIdentifier ? 0.85 : 0),
      generationId,
      requestId,
      fingerprint,
      creditsUsed,
      expectedCredits,
      generationMode,
      modelLabel,
      durationLabel,
      resolutionLabel,
      outputCount,
      nativeAudioEnabled,
      multiShotEnabled,
      promptText,
      mediaAssets,
      status,
      isCompleted,
      isCreditBurnReasonable,
    };
  }

  function postTelemetry(payload) {
    try {
      if (!payload.forceInspect && !shouldInspect(payload.url, payload.requestText)) return;
      const extracted = extractTelemetry(payload);
      const hasRecentGenerateIntent = Date.now() <= recentGenerateIntentUntil;
      const hasDiscoveredTaskId = Boolean(extracted.klingTaskId || extracted.generationId || extracted.requestId);
      if (hasRecentGenerateIntent || hasDiscoveredTaskId) {
        window.postMessage({
          source: SOURCE,
          type: 'KLING_GENERATION_PIPELINE_SIGNAL',
          payload: {
            generationRequestDetected: hasRecentGenerateIntent,
            taskIdDetected: hasDiscoveredTaskId,
            // Lets content-kling.js adopt a task id only from the submit (its
            // request carried the prompt) or a response about one task.
            requestHasPrompt: Boolean(extracted.promptText),
            responseTaskIdCount: countResponseTaskIds(payload.responseJson, payload.responseText),
            isListEndpoint: ASSET_HISTORY_URL_RE.test(payload.url) || TRADE_HISTORY_URL_RE.test(payload.url),
            klingTaskId: extracted.klingTaskId,
            generationId: extracted.generationId,
            requestId: extracted.requestId,
            identifierCandidates: extracted.identifierCandidates,
            identifierSource: extracted.identifierSource,
            identifierKind: extracted.identifierKind,
            method: payload.method,
            url: payload.url,
            source: payload.source,
            transport: payload.transport || payload.source,
            capturedAt: Date.now(),
          },
        }, location.origin);
      }
      const hasCorrelatableSignal = Boolean(
        extracted.generationId
        || extracted.requestId
        || (hasRecentGenerateIntent && (
          extracted.isCreditBurnReasonable
          || extracted.expectedCredits
          || extracted.isCompleted
          || extracted.mediaAssets?.length
          || extracted.promptText
        ))
      );
      if (!hasCorrelatableSignal) return;
      if (!extracted.status && !extracted.isCompleted && !extracted.isCreditBurnReasonable && !(hasRecentGenerateIntent && hasDiscoveredTaskId)) return;

      window.postMessage({
        source: SOURCE,
        type: 'KLING_NETWORK_USAGE',
        payload: {
          ...extracted,
          method: payload.method,
          url: payload.url,
          isAssetHistoryEndpoint: ASSET_HISTORY_URL_RE.test(payload.url),
          isTradeHistoryEndpoint: TRADE_HISTORY_URL_RE.test(payload.url),
          requestHasPrompt: Boolean(extracted.promptText),
          responseTaskIdCount: countResponseTaskIds(payload.responseJson, payload.responseText),
          ok: payload.ok,
          httpStatus: payload.httpStatus,
          source: payload.source,
          transport: payload.transport || payload.source,
          schemaVersion: 1,
          capturedAt: Date.now(),
          mediaAssets: extracted.mediaAssets,
          requestPreview: limitText(payload.requestText, 1500),
          responsePreview: limitText(payload.responseText, 3000),
        },
      }, location.origin);
    } catch {}
  }

  // Kling's credit balance (Credit Details: remaining = membership + top-up +
  // bonus) from /api/account/pointAndTicket. Forwarded as-is; the dashboard
  // parses it (backend utils/kling_balance.py) and shows it as credits left.
  const POINT_BALANCE_URL_RE = /\/api\/account\/pointAndTicket(?:[/?#]|$)/i;

  // ---- Credit Details ledger, fetched proactively (2026-11-11) ----
  //
  // What each generation really cost comes from Kling's Credit Details ledger
  // (/api/account/trade; backend utils/kling_trade_credits.py), and Kling's
  // page only loads it when someone opens Credit Details - so without that,
  // a wrong click-time estimate (1-5 recorded for a 25-50 credit video)
  // stayed wrong. Requested by Sarbjeet: "only the tool has to be open".
  //
  // The request is never guessed blind:
  // - the API host and the session's own query params come from the page's
  //   pointAndTicket call (made on every Kling page; same /api/account/ API);
  // - once anyone opens Credit Details in this browser, that exact request
  //   (path + params) is remembered in this origin's localStorage and replayed
  //   from then on (page reset to 1).
  // The response goes through the same postTradeHistoryTelemetry pipeline as
  // a passively seen ledger; content-kling.js sends only rows it hasn't sent.
  const TRADE_TEMPLATE_KEY = 'rmw_kling_trade_request_v1';
  const TRADE_REFRESH_MIN_GAP_MS = 60 * 1000;
  const TRADE_REFRESH_INTERVAL_MS = 5 * 60 * 1000;
  const TRADE_FIRST_REFRESH_DELAY_MS = 3000;
  const TRADE_PAGE_SIZE = 50;
  const TRADE_PAGE_PARAM_RE = /^(page|pageNum|pageNo|current|curPage)$/i;
  const TRADE_SIZE_PARAM_RE = /^(pageSize|size|limit|perPage)$/i;
  let klingAccountApi = null;           // { origin, params: [[k, v]] } from pointAndTicket
  let lastTradeRefreshAt = 0;
  let tradeRefreshTimersStarted = false;

  function readTradeTemplate() {
    try {
      const stored = JSON.parse(localStorage.getItem(TRADE_TEMPLATE_KEY) || 'null');
      return stored && typeof stored.origin === 'string' && typeof stored.path === 'string' ? stored : null;
    } catch {
      return null;
    }
  }

  // Called for a ledger response the PAGE itself made (Credit Details open).
  function rememberTradeTemplate(url, method) {
    if (`${method || 'GET'}`.toUpperCase() !== 'GET') return;
    try {
      const parsed = new URL(url, location.href);
      if (!URL_RE.test(parsed.hostname) || !TRADE_HISTORY_URL_RE.test(parsed.pathname)) return;
      localStorage.setItem(TRADE_TEMPLATE_KEY, JSON.stringify({
        origin: parsed.origin,
        path: parsed.pathname,
        params: [...parsed.searchParams.entries()].slice(0, 20),
        savedAt: Date.now(),
      }));
    } catch {}
  }

  function noteKlingAccountApi(url) {
    try {
      const parsed = new URL(url, location.href);
      const params = [...parsed.searchParams.entries()].filter(([key]) => key.toLowerCase() !== 'scope').slice(0, 20);
      // The balance refresh reads the same workspace (PERSONAL / TEAM) the page
      // last read, or the stored balance would flip between the two.
      const scope = parsed.searchParams.get('scope');
      klingAccountApi = { origin: parsed.origin, params, scope: scope || (klingAccountApi && klingAccountApi.scope) || null };
    } catch {}
  }

  function buildTradeRefreshUrl() {
    const template = readTradeTemplate();
    let url;
    if (template) {
      url = new URL(template.path, template.origin);
      for (const [key, value] of template.params || []) url.searchParams.set(key, value);
    } else if (klingAccountApi) {
      url = new URL('/api/account/trade', klingAccountApi.origin);
      for (const [key, value] of klingAccountApi.params) url.searchParams.set(key, value);
    } else {
      return null;
    }
    let hasPage = false;
    let hasSize = false;
    for (const key of [...url.searchParams.keys()]) {
      if (TRADE_PAGE_PARAM_RE.test(key)) { url.searchParams.set(key, '1'); hasPage = true; }
      if (TRADE_SIZE_PARAM_RE.test(key)) { url.searchParams.set(key, `${TRADE_PAGE_SIZE}`); hasSize = true; }
    }
    if (!hasPage) url.searchParams.set('page', '1');
    if (!hasSize) url.searchParams.set('pageSize', `${TRADE_PAGE_SIZE}`);
    return { url: url.href, fromTemplate: Boolean(template) };
  }

  function refreshKlingTradeHistory(reason) {
    const now = Date.now();
    if (now - lastTradeRefreshAt < TRADE_REFRESH_MIN_GAP_MS) return;
    const target = buildTradeRefreshUrl();
    if (!target || typeof rawFetch !== 'function') return;
    lastTradeRefreshAt = now;
    rawFetch.call(window, target.url, { method: 'GET', credentials: 'include', cache: 'no-store' })
      .then((response) => response.text().then((text) => ({ response, text })))
      .then(({ response, text }) => {
        const responseJson = parseJson(limitText(text));
        const rows = collectTradeHistoryRows(responseJson);
        console.debug('[RMW Kling Network] credit ledger refreshed', {
          reason, status: response.status, rows: rows.length, fromTemplate: target.fromTemplate,
        });
        if (!response.ok || !responseJson) return;
        postTradeHistoryTelemetry({
          source: 'trade_history_refresh',
          method: 'GET',
          url: target.url,
          responseJson,
          responseTextLength: text.length,
          ok: response.ok,
          httpStatus: response.status,
        });
      })
      .catch(() => {});
  }

  // The balance itself (credits left) is also only loaded by Credit Details,
  // so it is fetched the same way: same API host, /api/account/pointAndTicket.
  // Any successful /api/ call the page makes (it makes several on every
  // page) is enough to learn the host; the balance call, once seen, adds its
  // own params.
  const POINT_BALANCE_PATH = '/api/account/pointAndTicket';
  let lastBalanceSeenAt = 0;

  function noteKlingApiResponse(url, ok) {
    if (!ok) return;
    try {
      const parsed = new URL(url, location.href);
      if (!URL_RE.test(parsed.hostname) || !/^\/api\//i.test(parsed.pathname)) return;
      if (!klingAccountApi) klingAccountApi = { origin: parsed.origin, params: [] };
      startTradeRefreshTimers();
    } catch {}
  }

  function refreshKlingBalance(reason) {
    if (!klingAccountApi || typeof rawFetch !== 'function') return Promise.resolve();
    if (Date.now() - lastBalanceSeenAt < TRADE_REFRESH_MIN_GAP_MS) return Promise.resolve();
    const url = new URL(POINT_BALANCE_PATH, klingAccountApi.origin);
    for (const [key, value] of klingAccountApi.params) url.searchParams.set(key, value);
    if (klingAccountApi.scope) url.searchParams.set('scope', klingAccountApi.scope);
    return rawFetch.call(window, url.href, { method: 'GET', credentials: 'include', cache: 'no-store' })
      .then((response) => response.text().then((text) => ({ response, text })))
      .then(({ response, text }) => {
        const responseJson = parseJson(limitText(text));
        console.debug('[RMW Kling Network] credit balance refreshed', { reason, status: response.status });
        if (response.ok && responseJson) postPointBalanceTelemetry({ url: url.href, responseJson });
      })
      .catch(() => {});
  }

  function refreshKlingAccount(reason) {
    refreshKlingBalance(reason).then(() => refreshKlingTradeHistory(reason));
  }

  function startTradeRefreshTimers() {
    if (tradeRefreshTimersStarted) return;
    tradeRefreshTimersStarted = true;
    setTimeout(() => refreshKlingAccount('page_load'), TRADE_FIRST_REFRESH_DELAY_MS);
    setInterval(() => {
      if (document.visibilityState === 'hidden') return;
      refreshKlingAccount('interval');
    }, TRADE_REFRESH_INTERVAL_MS);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') refreshKlingAccount('tab_visible');
    });
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    const data = event.data;
    if (!data || data.source !== 'rmw-kling-content-telemetry' || data.type !== 'KLING_REQUEST_TRADE_HISTORY') return;
    refreshKlingAccount(`${data.payload?.reason || 'requested'}`.slice(0, 40));
  });

  function postPointBalanceTelemetry(payload) {
    try {
      if (!URL_RE.test(payload.url) || !POINT_BALANCE_URL_RE.test(payload.url)) return;
      const data = payload.responseJson?.data;
      if (!isObject(data) || data.total == null) return;
      // A signed-in Kling page: learn the account API host and params, start the refresh.
      noteKlingAccountApi(payload.url);
      lastBalanceSeenAt = Date.now();
      startTradeRefreshTimers();
      let scope = 'PERSONAL';
      try {
        scope = (new URL(payload.url, location.href).searchParams.get('scope') || 'PERSONAL').toUpperCase();
      } catch {}
      window.postMessage({
        source: SOURCE,
        type: 'KLING_POINT_BALANCE',
        payload: {
          scope,
          data: {
            total: data.total,
            points: Array.isArray(data.points) ? data.points.slice(0, 50) : [],
            tickets: Array.isArray(data.tickets) ? data.tickets.slice(0, 50) : [],
            nextApplyTime: data.nextApplyTime ?? null,
          },
          capturedAt: Date.now(),
        },
      }, location.origin);
    } catch {}
  }

  function postWalletTelemetry(payload) {
    try {
      if (!URL_RE.test(payload.url) || !WALLET_URL_RE.test(payload.url)) return;
      if (Date.now() > recentGenerateIntentUntil) return;
      const balance = pickWalletBalance(payload.responseJson);
      if (balance == null) return;
      window.postMessage({
        source: SOURCE,
        type: 'KLING_WALLET_BALANCE',
        payload: {
          balance,
          method: payload.method,
          url: payload.url,
          ok: payload.ok,
          httpStatus: payload.httpStatus,
          source: payload.source,
          transport: payload.transport || payload.source,
          schemaVersion: 1,
          capturedAt: Date.now(),
        },
      }, location.origin);
    } catch {}
  }

  function postTradeHistoryTelemetry(payload) {
    try {
      if (!URL_RE.test(payload.url) || !TRADE_HISTORY_URL_RE.test(payload.url)) return;
      const rows = collectTradeHistoryRows(payload.responseJson);
      // The page's own Credit Details request: remember it for the proactive refresh.
      if (payload.source !== 'trade_history_refresh' && rows.length && payload.ok !== false) {
        rememberTradeTemplate(payload.url, payload.method);
      }
      const parserDiagnostics = rows.parserDiagnostics || {};
      window.postMessage({
        source: SOURCE,
        type: 'KLING_TRADE_HISTORY',
        payload: {
          rows,
          rowsSeen: rows.length,
          parserDiagnostics,
          jsonParsed: Boolean(payload.responseJson),
          responseTextLength: Number(payload.responseTextLength || 0) || `${payload.responseText || ''}`.length,
          method: payload.method,
          url: payload.url,
          ok: payload.ok,
          httpStatus: payload.httpStatus,
          source: payload.source,
          transport: payload.transport || payload.source,
          schemaVersion: 1,
          capturedAt: Date.now(),
        },
      }, location.origin);
    } catch {}
  }

  function postAssetHistoryTelemetry(payload) {
    try {
      if (!URL_RE.test(payload.url) || !ASSET_HISTORY_URL_RE.test(payload.url)) return;
      if (/\/api\/(?:works\/mixPublish|invitation\/record\/list)(?:[/?#]|$)/i.test(payload.url)) return;
      const rows = collectAssetHistoryRows(payload.responseJson);
      const parserDiagnostics = rows.parserDiagnostics || {};
      window.postMessage({
        source: SOURCE,
        type: 'KLING_ASSET_HISTORY',
        payload: {
          rows,
          rowsSeen: rows.length,
          parserDiagnostics,
          jsonParsed: Boolean(payload.responseJson),
          responseTextLength: Number(payload.responseTextLength || 0) || `${payload.responseText || ''}`.length,
          method: payload.method,
          url: payload.url,
          ok: payload.ok,
          httpStatus: payload.httpStatus,
          source: payload.source,
          transport: payload.transport || payload.source,
          schemaVersion: 1,
          capturedAt: Date.now(),
        },
      }, location.origin);
    } catch {}
  }

  async function probeKlingEndpoint(candidate) {
    const startedAt = Date.now();
    const label = `${candidate?.label || 'endpoint'}`.slice(0, 40);
    const path = `${candidate?.path || ''}`;
    try {
      const fetcher = rawFetch || window.fetch;
      if (typeof fetcher !== 'function') {
        return { label, ok: false, status: 'no_fetch', durationMs: Date.now() - startedAt };
      }
      const url = new URL(path, location.origin).href;
      const response = await fetcher.call(window, url, {
        method: 'GET',
        credentials: 'include',
        cache: 'no-store',
      });
      const text = await response.clone().text().catch(() => '');
      const json = parseJson(limitText(text));
      const rows = label === 'trade'
        ? collectTradeHistoryRows(json).length
        : collectAssetHistoryRows(json).length;
      return {
        label,
        ok: response.status < 500,
        status: response.status,
        rows,
        url: compactEndpointForProbe(url),
        durationMs: Date.now() - startedAt,
      };
    } catch (error) {
      return {
        label,
        ok: false,
        status: `${error?.name || 'error'}`.slice(0, 60),
        durationMs: Date.now() - startedAt,
      };
    }
  }

  function compactEndpointForProbe(value = '') {
    try {
      const url = new URL(`${value || ''}`, location.href);
      return `${url.pathname}${url.search ? '?' : ''}`.slice(0, 120);
    } catch {
      return `${value || ''}`.slice(0, 120);
    }
  }

  async function postDiagnosticPong(payload = {}) {
    const endpointProbes = [];
    for (const candidate of ENDPOINT_PROBE_CANDIDATES) {
      endpointProbes.push(await probeKlingEndpoint(candidate));
    }
    try {
      window.postMessage({
        source: SOURCE,
        type: 'KLING_CAPTURE_DIAGNOSTIC_PONG',
        payload: {
          pingId: `${payload.pingId || ''}`.slice(0, 120),
          dummy: true,
          hookInstalled: true,
          endpointProbes,
          respondedAt: Date.now(),
        },
      }, location.origin);
    } catch {}
  }

  window.addEventListener('message', (event) => {
    try {
      if (event?.source !== window) return;
      if (event?.origin !== location.origin) return;
      if (event?.data?.source !== 'rmw-kling-content-telemetry') return;
      if (event?.data?.type === 'KLING_CAPTURE_DIAGNOSTIC_PING') {
        postDiagnosticPong(event.data.payload || {});
        return;
      }
      if (event?.data?.type !== 'KLING_GENERATE_INTENT') return;
      recentGenerateIntentUntil = Math.max(recentGenerateIntentUntil, Date.now() + GENERATE_INTENT_WINDOW_MS);
    } catch {}
  }, false);

  const originalWindowOpen = window.open;
  if (typeof originalWindowOpen === 'function') {
    window.open = function rmwKlingWindowOpen(url, target, features) {
      const normalizedUrl = normalizeUrl(url);
      let opened = null;
      try {
        opened = originalWindowOpen.apply(this, arguments);
      } catch (error) {
        postGoogleOauthPopupBlocked(normalizedUrl, target, features);
        throw error;
      }
      if (!opened) {
        postGoogleOauthPopupBlocked(normalizedUrl, target, features);
      }
      return opened;
    };
  }

  const originalFetch = window.fetch;
  rawFetch = originalFetch;
  if (typeof originalFetch === 'function') {
    window.fetch = async function rmwKlingFetch(input, init) {
      const method = `${init?.method || input?.method || 'GET'}`.toUpperCase();
      const url = normalizeUrl(input);
      const requestText = await requestBodyFromFetchArgs(input, init);
      const response = await originalFetch.apply(this, arguments);

      try {
        const cloned = response.clone();
        cloned.text().then((text) => {
          const responseJson = parseJson(text);
          const responseText = limitText(text);
          postTelemetry({
            source: 'fetch_response',
            method,
            url,
            requestText,
            requestJson: parseJson(requestText),
            responseText,
            responseTextLength: `${text || ''}`.length,
            responseJson,
            ok: response.ok,
            httpStatus: response.status,
          });
          noteKlingApiResponse(url, response.ok);
          postPointBalanceTelemetry({ url: url, responseJson });
          postWalletTelemetry({
            source: 'wallet_fetch_response',
            method,
            url,
            responseJson,
            ok: response.ok,
            httpStatus: response.status,
          });
          postTradeHistoryTelemetry({
            source: 'trade_history_fetch_response',
            method,
            url,
            responseText,
            responseTextLength: `${text || ''}`.length,
            responseJson,
            ok: response.ok,
            httpStatus: response.status,
          });
          postAssetHistoryTelemetry({
            source: 'asset_history_fetch_response',
            method,
            url,
            responseText,
            responseTextLength: `${text || ''}`.length,
            responseJson,
            ok: response.ok,
            httpStatus: response.status,
          });
        }).catch(() => {});
      } catch {}

      return response;
    };
  }

  const OriginalXhr = window.XMLHttpRequest;
  if (typeof OriginalXhr === 'function') {
    const originalOpen = OriginalXhr.prototype.open;
    const originalSend = OriginalXhr.prototype.send;

    OriginalXhr.prototype.open = function rmwKlingXhrOpen(method, url) {
      this.__rmwKlingMethod = `${method || 'GET'}`.toUpperCase();
      this.__rmwKlingUrl = normalizeUrl(url);
      return originalOpen.apply(this, arguments);
    };

    OriginalXhr.prototype.send = function rmwKlingXhrSend(body) {
      const requestText = limitText(body, MAX_BODY_LENGTH);
      this.addEventListener('loadend', () => {
        try {
          const contentType = `${this.getResponseHeader?.('content-type') || ''}`;
          if (this.response instanceof Blob && isLikelyMediaResponse(this.__rmwKlingUrl || this.responseURL || '', contentType)) {
            rememberBlobSource(this.response, this.__rmwKlingUrl || this.responseURL || '');
          }
          let responseJson = null;
          let responseText = '';
          if (this.responseType && this.responseType !== 'text') {
            if (this.responseType === 'json' && this.response && typeof this.response === 'object') {
              responseJson = this.response;
              responseText = limitText(JSON.stringify(this.response));
            } else if (!this.responseType && typeof this.responseText === 'string') {
              responseJson = parseJson(this.responseText);
              responseText = limitText(this.responseText);
            }
          } else {
            responseJson = parseJson(this.responseText);
            responseText = limitText(this.responseText);
          }
          postTelemetry({
            source: 'xhr_response',
            method: this.__rmwKlingMethod || 'GET',
            url: this.__rmwKlingUrl || '',
            requestText,
            requestJson: parseJson(requestText),
            responseText,
            responseTextLength: `${this.responseText || responseText || ''}`.length,
            responseJson,
            ok: this.status >= 200 && this.status < 400,
            httpStatus: this.status,
          });
          noteKlingApiResponse(this.__rmwKlingUrl || '', this.status >= 200 && this.status < 400);
          postPointBalanceTelemetry({ url: this.__rmwKlingUrl || '', responseJson });
          postWalletTelemetry({
            source: 'wallet_xhr_response',
            method: this.__rmwKlingMethod || 'GET',
            url: this.__rmwKlingUrl || '',
            responseJson,
            ok: this.status >= 200 && this.status < 400,
            httpStatus: this.status,
          });
          postTradeHistoryTelemetry({
            source: 'trade_history_xhr_response',
            method: this.__rmwKlingMethod || 'GET',
            url: this.__rmwKlingUrl || '',
            responseJson,
            responseTextLength: `${this.responseText || responseText || ''}`.length,
            ok: this.status >= 200 && this.status < 400,
            httpStatus: this.status,
          });
          postAssetHistoryTelemetry({
            source: 'asset_history_xhr_response',
            method: this.__rmwKlingMethod || 'GET',
            url: this.__rmwKlingUrl || '',
            responseText,
            responseTextLength: `${this.responseText || responseText || ''}`.length,
            responseJson,
            ok: this.status >= 200 && this.status < 400,
            httpStatus: this.status,
          });
        } catch {}
      });
      return originalSend.apply(this, arguments);
    };
  }

  function shouldInspectLiveMessage(url, messageText) {
    if (!URL_RE.test(url)) return false;
    if (!messageText || messageText.length > MAX_TEXT_LENGTH) return false;
    const haystack = `${url}\n${messageText}`;
    return /(generation|generate|task|job|work|status|state|credit|consume|cost|settle|complete|queue|process)/i.test(haystack);
  }

  function postLiveTelemetry({ source, url, messageText, ok = true }) {
    try {
      const responseText = limitText(messageText);
      if (!shouldInspectLiveMessage(url, responseText)) return;
      postTelemetry({
        source,
        transport: source,
        method: source === 'eventsource_message' ? 'SSE' : 'WS',
        url,
        requestText: '',
        requestJson: null,
        responseText,
        responseJson: parseJson(responseText),
        ok,
        httpStatus: null,
        forceInspect: true,
      });
    } catch {}
  }

  const OriginalWebSocket = window.WebSocket;
  if (typeof OriginalWebSocket === 'function') {
    window.WebSocket = function rmwKlingWebSocket(url, protocols) {
      const socket = protocols === undefined
        ? new OriginalWebSocket(url)
        : new OriginalWebSocket(url, protocols);
      const normalizedUrl = normalizeUrl(url);

      try {
        socket.addEventListener('message', (event) => {
          if (typeof event?.data !== 'string') return;
          postLiveTelemetry({
            source: 'websocket_message',
            url: normalizedUrl,
            messageText: event.data,
            ok: socket.readyState === OriginalWebSocket.OPEN,
          });
        });
      } catch {}

      return socket;
    };
    window.WebSocket.prototype = OriginalWebSocket.prototype;
    Object.defineProperty(window.WebSocket, 'OPEN', { value: OriginalWebSocket.OPEN });
    Object.defineProperty(window.WebSocket, 'CONNECTING', { value: OriginalWebSocket.CONNECTING });
    Object.defineProperty(window.WebSocket, 'CLOSING', { value: OriginalWebSocket.CLOSING });
    Object.defineProperty(window.WebSocket, 'CLOSED', { value: OriginalWebSocket.CLOSED });
  }

  const OriginalEventSource = window.EventSource;
  if (typeof OriginalEventSource === 'function') {
    window.EventSource = function rmwKlingEventSource(url, eventSourceInitDict) {
      const eventSource = new OriginalEventSource(url, eventSourceInitDict);
      const normalizedUrl = normalizeUrl(url);
      try {
        eventSource.addEventListener('message', (event) => {
          postLiveTelemetry({
            source: 'eventsource_message',
            url: normalizedUrl,
            messageText: event?.data || '',
            ok: eventSource.readyState !== OriginalEventSource.CLOSED,
          });
        });
      } catch {}
      return eventSource;
    };
    window.EventSource.prototype = OriginalEventSource.prototype;
    Object.defineProperty(window.EventSource, 'CONNECTING', { value: OriginalEventSource.CONNECTING });
    Object.defineProperty(window.EventSource, 'OPEN', { value: OriginalEventSource.OPEN });
    Object.defineProperty(window.EventSource, 'CLOSED', { value: OriginalEventSource.CLOSED });
  }
})();
