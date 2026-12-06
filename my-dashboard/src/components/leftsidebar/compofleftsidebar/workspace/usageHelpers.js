// Usage dashboard helpers for Tools.jsx (MNT-005, round 10: moved out of the 4,800-line
// component unchanged). Charts are in UsageCharts.jsx.
import { normalizeToolSlug } from './toolSlug';

export const formatUsageNumber = (value) => {
  const numericValue = Number(value || 0);
  return Number.isFinite(numericValue) ? numericValue.toFixed(numericValue % 1 === 0 ? 0 : 2) : '0';
};

export const formatUsageDate = (value) => {
  if (!value) return 'N/A';
  const normalizedValue = `${value}`;
  const dateOnlyMatch = normalizedValue.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  const parsed = dateOnlyMatch
    ? new Date(Number(dateOnlyMatch[1]), Number(dateOnlyMatch[2]) - 1, Number(dateOnlyMatch[3]), 12, 0, 0, 0)
    : new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleDateString();
};

export const formatUsageDateTime = (value) => {
  if (!value) return 'N/A';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString([], {
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
};

const parseUsageDateValue = (value) => {
  if (!value) return null;
  const normalizedValue = `${value}`;
  const dateOnlyMatch = normalizedValue.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  const parsed = dateOnlyMatch
    ? new Date(Number(dateOnlyMatch[1]), Number(dateOnlyMatch[2]) - 1, Number(dateOnlyMatch[3]), 12, 0, 0, 0)
    : new Date(value);
  if (Number.isNaN(parsed.getTime())) return null;
  return parsed;
};

export const toUsageDateKey = (value) => {
  const parsed = parseUsageDateValue(value);
  if (!parsed) return '';
  const year = parsed.getFullYear();
  const month = `${parsed.getMonth() + 1}`.padStart(2, '0');
  const day = `${parsed.getDate()}`.padStart(2, '0');
  return `${year}-${month}-${day}`;
};

export const formatUsageShortDate = (value) => {
  const parsed = parseUsageDateValue(value);
  if (!parsed) return formatUsageDate(value);
  return parsed.toLocaleDateString([], {
    month: 'short',
    day: 'numeric',
  });
};

export const getUsageAxisLabelLines = (value, maxCharsPerLine = 12, maxLines = 2) => {
  const normalized = `${value || ''}`.trim();
  if (!normalized) return ['Unknown'];

  const words = normalized.split(/\s+/).filter(Boolean);
  const lines = [];

  if (words.length > 1) {
    let currentLine = '';
    words.forEach((word) => {
      const candidate = currentLine ? `${currentLine} ${word}` : word;
      if (candidate.length <= maxCharsPerLine || !currentLine) {
        currentLine = candidate;
        return;
      }
      lines.push(currentLine);
      currentLine = word;
    });
    if (currentLine) lines.push(currentLine);
  } else {
    for (let index = 0; index < normalized.length; index += maxCharsPerLine) {
      lines.push(normalized.slice(index, index + maxCharsPerLine));
    }
  }

  if (lines.length <= maxLines) return lines;
  const visibleLines = lines.slice(0, maxLines);
  visibleLines[maxLines - 1] = `${visibleLines[maxLines - 1].slice(0, Math.max(maxCharsPerLine - 1, 1))}…`;
  return visibleLines;
};

export const getUsageChartAxisMax = (values = [], minimum = 1) => {
  const rawMax = Math.max(minimum, ...values.map((value) => Number(value || 0)));
  if (rawMax <= minimum) return minimum;

  const withHeadroom = rawMax * 1.15;
  const magnitude = 10 ** Math.max(0, Math.floor(Math.log10(withHeadroom)));
  const normalized = withHeadroom / magnitude;

  let niceNormalized = 1;
  if (normalized <= 1) niceNormalized = 1;
  else if (normalized <= 2) niceNormalized = 2;
  else if (normalized <= 2.5) niceNormalized = 2.5;
  else if (normalized <= 5) niceNormalized = 5;
  else niceNormalized = 10;

  return niceNormalized * magnitude;
};

export const USAGE_DATE_RANGE_MAX_DAYS = 3700;

export const getUsageDateRangeKeys = (dateFrom, dateTo) => {
  const start = parseUsageDateValue(dateFrom);
  const end = parseUsageDateValue(dateTo);
  if (!start || !end || start > end) return [];

  const values = [];
  const cursor = new Date(start);
  let guard = 0;

  // Round 11 (BUG-R11-F2-06): 10 years (was 1,100 days, which silently cut longer ranges -
  // the Charts totals now come from the loaded rows themselves, see Tools.jsx).
  while (cursor <= end && guard < USAGE_DATE_RANGE_MAX_DAYS) {
    values.push(toUsageDateKey(cursor));
    cursor.setDate(cursor.getDate() + 1);
    guard += 1;
  }

  return values;
};

export const formatUsageCredentialTitle = (credentialLabel, credentialId) => {
  const normalizedLabel = `${credentialLabel || ''}`.trim();
  const numericCredentialId = Number(credentialId || 0);
  if (normalizedLabel && numericCredentialId > 0) {
    return `${normalizedLabel} (Credential #${numericCredentialId})`;
  }
  if (normalizedLabel) return normalizedLabel;
  if (numericCredentialId > 0) return `Credential #${numericCredentialId}`;
  return 'No credential';
};

const formatUsageCredentialMeta = (credentialId, credentialScope) => {
  const numericCredentialId = Number(credentialId || 0);
  return [
    numericCredentialId > 0 ? `ID ${numericCredentialId}` : '',
    `${credentialScope || ''}`.trim(),
  ].filter(Boolean).join(' · ');
};

export const resolveCurrentCreditsValue = (summary, recentEvents = []) => {
  if (summary?.currentCredits != null) {
    return summary.currentCredits;
  }
  for (const event of recentEvents) {
    if (event?.creditsAfter != null) return event.creditsAfter;
    if (event?.creditsBefore != null) return event.creditsBefore;
    if (event?.metadata?.currentCredits != null) return event.metadata.currentCredits;
  }
  return null;
};

export const getUsageTimestamp = (value) => {
  if (!value) return 0;
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 0 : parsed.getTime();
};

export const getUsageUserLabel = (entry) => entry?.userName || entry?.userEmail || `User #${entry?.userId}`;

export const getUsageUserKey = (entry) => {
  const numericUserId = Number(entry?.userId || 0);
  if (numericUserId > 0) return `user:${numericUserId}`;
  return `user:${`${entry?.userEmail || entry?.userName || 'unknown'}`.trim().toLowerCase()}`;
};

export const getUsageCredentialKey = (entry) => {
  const numericCredentialId = Number(entry?.credentialId || 0);
  if (numericCredentialId > 0) return `credential:${numericCredentialId}`;
  return `credential:none:${`${entry?.credentialLabel || 'No credential'}`.trim().toLowerCase() || 'no-credential'}`;
};

export const isKlingUsageTool = (tool) => {
  const normalizedToolSlug = normalizeToolSlug(typeof tool === 'string' ? tool : tool?.slug);
  return normalizedToolSlug === 'kling' || normalizedToolSlug === 'kling-ai' || normalizedToolSlug === 'klingai';
};

export const normalizeUsageCredentialLabel = (value) => `${value || ''}`.trim().toLowerCase();

export const resolveUsageCredentialLabel = (entry, credentialLabelMap) => {
  const numericCredentialId = Number(entry?.credentialId || 0);
  const mappedLabel = numericCredentialId > 0 ? `${credentialLabelMap.get(numericCredentialId) || ''}`.trim() : '';
  if (mappedLabel) return mappedLabel;
  return `${entry?.credentialLabel || ''}`.trim();
};

export const hasDisplayableUsageCredential = (entry) => {
  const numericCredentialId = Number(entry?.credentialId || 0);
  if (numericCredentialId > 0) return true;
  return Boolean(normalizeUsageCredentialLabel(entry?.credentialLabel));
};

const getUsageEventMetadata = (event) => (
  event?.metadata && typeof event.metadata === 'object' ? event.metadata : {}
);

export const getUsageEventPrompt = (event) => (
  `${event?.promptText || getUsageEventMetadata(event)?.promptCapture?.text || ''}`.trim()
);

// Round 11 (BUG-R11-F2-03): the metadata comes from the extension's usage-event POST with no
// shape check - a value that is an object (or array) rendered as a React child threw and the
// error boundary replaced the whole Credits view for every admin. Only text / numbers show.
const asSettingLabel = (value) => (
  typeof value === 'string' || typeof value === 'number' ? `${value}` : ''
);

export const getUsageEventSettings = (event) => {
  const metadata = getUsageEventMetadata(event);
  const settings = metadata.generationSettings && typeof metadata.generationSettings === 'object'
    ? metadata.generationSettings
    : {};
  return [
    settings.generationMode || metadata.generationMode || event?.metadata?.rawGenerationMode,
    settings.modelLabel || event?.modelLabel,
    settings.resolutionLabel || event?.resolutionLabel,
    settings.durationLabel || event?.durationLabel,
    settings.aspectRatioLabel || metadata.aspectRatioLabel,
    settings.outputCount ? `${settings.outputCount} output${Number(settings.outputCount) === 1 ? '' : 's'}` : '',
    settings.nativeAudio ? 'Native audio' : '',
    settings.multiShot ? 'Multi-shot' : '',
  ].map(asSettingLabel).filter(Boolean);
};

export const getUsageEventMediaAssets = (event, role) => {
  const mediaAssets = getUsageEventMetadata(event)?.mediaAssets;
  if (!Array.isArray(mediaAssets)) return [];
  const resolveAssetUrl = (asset) => `${
    asset.permanentUrl
      || asset.openUrl
      || asset.downloadUrl
      || asset.upload?.openUrl
      || asset.upload?.url
      || asset.storageUrl
      || asset.rawUrl
      || asset.url
      || ''
  }`.trim();
  const normalizedAssets = mediaAssets
    .filter((asset) => asset && typeof asset === 'object' && resolveAssetUrl(asset))
    .map((asset) => {
      const resolvedUrl = resolveAssetUrl(asset);
      const generatedOriginFrame = /output(?:[_\-.]|%)/i.test(resolvedUrl) && /\.origin(?:[?#]|$)/i.test(resolvedUrl);
      return {
        ...asset,
        url: resolvedUrl,
        assetRole: generatedOriginFrame ? 'output' : asset.assetRole,
      };
    })
    .filter((asset) => {
      const assetRole = `${asset.assetRole || ''}`.trim().toLowerCase();
      if (role === 'input') return assetRole === 'input';
      if (role === 'output') return assetRole !== 'input';
      return true;
    });
  const stableUrls = new Set(normalizedAssets
    .filter((asset) => /^https?:\/\//i.test(asset.url))
    .map((asset) => `${asset.blobUrl || ''}`.trim())
    .filter(Boolean));
  const hasAuthoritativeOutput = role === 'output' && normalizedAssets.some((asset) => {
    const source = `${asset.source || ''}`.trim().toLowerCase();
    return source && !['dom', 'blob_source'].includes(source) && /^https?:\/\//i.test(asset.url);
  });
  return normalizedAssets
    .filter((asset) => {
      if (!hasAuthoritativeOutput) return true;
      const source = `${asset.source || ''}`.trim().toLowerCase();
      return !['dom', 'blob_source'].includes(source) && !/^blob:/i.test(asset.url);
    })
    .filter((asset) => !/^blob:/i.test(asset.url) || !stableUrls.has(`${asset.url || asset.blobUrl || ''}`.trim()))
    .sort((left, right) => {
      const score = (asset) => {
        if (asset.permanentUrl || asset.openUrl || asset.upload?.url || asset.storageUrl) return 0;
        if (/^https?:\/\//i.test(asset.url) && `${asset.assetType || asset.mimetype || ''}`.toLowerCase().includes('video')) return 1;
        if (/^https?:\/\//i.test(asset.url)) return 2;
        return 3;
      };
      return score(left) - score(right);
    });
};

export const formatUsageAssetLabel = (asset, index) => {
  const type = `${asset?.assetType || asset?.mimetype || ''}`.toLowerCase().includes('video') ? 'Video' : 'Image';
  const source = `${asset?.source || ''}`.trim();
  return `${type} ${index + 1}${source ? ` - ${source.replace(/_/g, ' ')}` : ''}`;
};

export const downloadBlobResponse = (response, fallbackFilename) => {
  const blob = response?.data;
  if (!blob) return;
  const disposition = `${response?.headers?.['content-disposition'] || ''}`;
  const filenameMatch = disposition.match(/filename\*?=(?:UTF-8''|")?([^";]+)/i);
  const filename = filenameMatch ? decodeURIComponent(filenameMatch[1].replace(/"$/g, '')) : fallbackFilename;
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename || fallbackFilename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
};

export const compareUsageAggregateTotals = (left, right) => {
  if (Number(right?.creditsBurned || 0) !== Number(left?.creditsBurned || 0)) {
    return Number(right?.creditsBurned || 0) - Number(left?.creditsBurned || 0);
  }
  if (Number(right?.expectedCredits || 0) !== Number(left?.expectedCredits || 0)) {
    return Number(right?.expectedCredits || 0) - Number(left?.expectedCredits || 0);
  }
  if (Number(right?.generateClicks || 0) !== Number(left?.generateClicks || 0)) {
    return Number(right?.generateClicks || 0) - Number(left?.generateClicks || 0);
  }
  return getUsageTimestamp(right?.lastEventAt) - getUsageTimestamp(left?.lastEventAt);
};

export const USAGE_USER_CHART_COLORS = [
  'var(--tools-chart-series-1)',
  'var(--tools-chart-series-2)',
  'var(--tools-chart-series-3)',
  'var(--tools-chart-series-4)',
  'var(--tools-chart-series-5)',
  'var(--tools-chart-series-6)',
  'var(--tools-chart-series-7)',
];

// MNT-005 (round 11): the Charts view's aggregation, moved out of Tools.jsx unchanged (it
// was a 130-line useMemo) so it can be tested on its own: daily series, per-user totals,
// per-day user breakdown, total / average / peak.
export const buildUsageCharts = (rows = [], dateFrom = '', dateTo = '') => {
  const dailyMap = new Map();
  const userMap = new Map();
  const dailyUserMap = new Map();

  rows.forEach((row) => {
    const dateKey = toUsageDateKey(row.date);
    const creditsBurned = Number(row.creditsBurned || 0);
    const generateClicks = Number(row.generateClicks || 0);
    const lastEventAt = row.lastEventAt || '';
    const lastEventTime = getUsageTimestamp(lastEventAt);

    if (dateKey) {
      const dailyEntry = dailyMap.get(dateKey) || {
        date: dateKey,
        creditsBurned: 0,
        generateClicks: 0,
      };
      dailyEntry.creditsBurned += creditsBurned;
      dailyEntry.generateClicks += generateClicks;
      dailyMap.set(dateKey, dailyEntry);

      if (!dailyUserMap.has(dateKey)) {
        dailyUserMap.set(dateKey, new Map());
      }
      const perDayUserMap = dailyUserMap.get(dateKey);
      const userKey = getUsageUserKey(row);
      if (!perDayUserMap.has(userKey)) {
        perDayUserMap.set(userKey, {
          key: userKey,
          userId: row.userId,
          userName: row.userName || '',
          userEmail: row.userEmail || '',
          creditsBurned: 0,
        });
      }
      const perDayUserEntry = perDayUserMap.get(userKey);
      perDayUserEntry.creditsBurned += creditsBurned;
    }

    const userKey = getUsageUserKey(row);
    if (!userMap.has(userKey)) {
      userMap.set(userKey, {
        key: userKey,
        userId: row.userId,
        userName: row.userName || '',
        userEmail: row.userEmail || '',
        creditsBurned: 0,
        generateClicks: 0,
        lastEventAt,
        lastEventTime,
      });
    }

    const userEntry = userMap.get(userKey);
    userEntry.creditsBurned += creditsBurned;
    userEntry.generateClicks += generateClicks;
    if (lastEventTime >= userEntry.lastEventTime) {
      userEntry.lastEventAt = lastEventAt;
      userEntry.lastEventTime = lastEventTime;
    }
  });

  const requestedDateKeys = getUsageDateRangeKeys(dateFrom, dateTo);
  const sortedKnownDateKeys = Array.from(dailyMap.keys()).sort((left, right) => left.localeCompare(right));
  const dailySeries = (requestedDateKeys.length ? requestedDateKeys : sortedKnownDateKeys).map((dateKey) => {
    const dayEntry = dailyMap.get(dateKey);
    return {
      date: dateKey,
      creditsBurned: Number(dayEntry?.creditsBurned || 0),
      generateClicks: Number(dayEntry?.generateClicks || 0),
    };
  });

  const userSeries = Array.from(userMap.values())
    .sort((left, right) => {
      const totalsComparison = compareUsageAggregateTotals(left, right);
      if (totalsComparison !== 0) return totalsComparison;
      return getUsageUserLabel(left).localeCompare(getUsageUserLabel(right));
    })
    .map((entry) => {
      const nextEntry = { ...entry };
      delete nextEntry.lastEventTime;
      return nextEntry;
    });

  const userDailySeriesByDate = new Map(
    dailySeries.map((dayEntry) => {
      const perDayEntries = Array.from((dailyUserMap.get(dayEntry.date) || new Map()).values())
        .map((entry) => ({
          ...entry,
          label: getUsageUserLabel(entry),
          shortLabel: getUsageUserLabel(entry).slice(0, 18),
          creditsBurned: Number(entry.creditsBurned || 0),
        }))
        .sort((left, right) => {
          if (Number(right.creditsBurned || 0) !== Number(left.creditsBurned || 0)) {
            return Number(right.creditsBurned || 0) - Number(left.creditsBurned || 0);
          }
          return getUsageUserLabel(left).localeCompare(getUsageUserLabel(right));
        });
      return [dayEntry.date, perDayEntries];
    })
  );

  // Round 11 (BUG-R11-F2-06): total / peak from EVERY loaded day, not only the days listed in
  // the date range - a range past the list's limit dropped its newest months from the
  // headline while the per-user bars (built from all rows) showed the full amount.
  const allLoadedDays = Array.from(dailyMap.entries()).map(([dateKey, dayEntry]) => ({
    date: dateKey,
    creditsBurned: Number(dayEntry?.creditsBurned || 0),
    generateClicks: Number(dayEntry?.generateClicks || 0),
  }));
  const peakDay = allLoadedDays.reduce((best, current) => {
    if (!best || current.creditsBurned > best.creditsBurned) return current;
    return best;
  }, null);

  const totalCreditsBurned = allLoadedDays.reduce((sum, item) => sum + Number(item.creditsBurned || 0), 0);

  return {
    dailySeries,
    userSeries,
    totalCreditsBurned,
    selectedDayCount: dailySeries.length,
    averageDailyBurn: dailySeries.length ? totalCreditsBurned / dailySeries.length : 0,
    peakDay,
    topUser: userSeries[0] || null,
    availableDateKeys: dailySeries.map((entry) => entry.date),
    userDailySeriesByDate,
  };
};
