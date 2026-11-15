const DATA_IMAGE_PREFIX = /^data:image\/[a-z0-9.+-]+;base64,/i;
const SUPPORTED_AVATAR_URL = /^(https?:\/\/|blob:|\/)/i;
// The API sends uploaded photos as "/api/avatars/<key>" links (see
// backend/utils/avatar_urls.py). Where the API lives on another origin (local
// development), point them at it.
const API_ORIGIN = (import.meta.env.VITE_API_URL || '').replace(/\/+$/, '');

export function normalizeAvatarSrc(avatar) {
  if (typeof avatar !== 'string') {
    return null;
  }

  const value = avatar.trim();
  if (!value) {
    return null;
  }

  if (value.startsWith('/api/') && /^https?:\/\//i.test(API_ORIGIN)) {
    return `${API_ORIGIN}${value}`;
  }

  if (DATA_IMAGE_PREFIX.test(value) || SUPPORTED_AVATAR_URL.test(value)) {
    return value;
  }

  return null;
}

export function getAvatarInitials(name) {
  return (
    name
      ?.split(' ')
      .map((part) => part[0])
      .join('')
      .toUpperCase()
      .slice(0, 2) || '?'
  );
}
