// The tool-slug normalizer shared by Tools.jsx and usageReport.jsx (MNT-005, round 10).
export const normalizeToolSlug = (value) => {
  const normalized = `${value || ''}`.trim().toLowerCase();
  const slugified = normalized.replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
  if (slugified === 'chat-gpt') return 'chatgpt';
  if (['enhencor', 'enhencer', 'enhancer'].includes(slugified)) return 'enhancor';
  if (['eleven-labs', 'eleven-lab'].includes(slugified)) return 'elevenlabs';
  if (slugified === 'pintrest') return 'pinterest';
  return slugified;
};
