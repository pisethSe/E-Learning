const DEFAULT_API_BASE_URL = "http://127.0.0.1:8000";
// Re-fetching the whole catalog every 15s cost ~550 KB per tab per poll and
// re-rendered hundreds of cards. 3 minutes is plenty for a study library, and
// polling now pauses while the tab is hidden.
export const LIVE_DATA_REFRESH_MS = 180000;
const THUMBNAIL_TRANSFORM = "f_auto,q_auto,w_160,h_160,c_fill";

export const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL || DEFAULT_API_BASE_URL
).replace(/\/$/, "");

function buildUrl(path) {
  return `${API_BASE_URL}${path}`;
}

function normalizeExternalUrl(value) {
  const trimmedValue = String(value || "").trim();

  if (!trimmedValue) {
    return "";
  }

  if (/^([a-z][a-z\d+\-.]*:)?\/\//i.test(trimmedValue) || trimmedValue.startsWith("/")) {
    return trimmedValue;
  }

  return `https://${trimmedValue}`;
}

async function parseJsonResponse(response, label) {
  if (!response.ok) {
    throw new Error(`Failed to fetch ${label}: ${response.status}`);
  }

  return response.json();
}

export async function fetchResources(params = {}, options = {}) {
  const searchParams = new URLSearchParams();

  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") {
      searchParams.set(key, String(value));
    }
  });

  const queryString = searchParams.toString();
  const url = queryString
    ? buildUrl(`/api/resources/?${queryString}`)
    : buildUrl("/api/resources/");

  const response = await fetch(url, {
    signal: options.signal,
    // "no-cache" lets the browser revalidate with an ETag so a re-poll costs a
    // few hundred bytes instead of the full catalog again.
    cache: "no-cache",
  });

  return parseJsonResponse(response, "resources");
}

function applyCloudinaryThumbnailTransform(fileUrl) {
  if (!fileUrl || !fileUrl.includes("res.cloudinary.com") || !fileUrl.includes("/upload/")) {
    return fileUrl;
  }

  return fileUrl.replace("/upload/", `/upload/${THUMBNAIL_TRANSFORM}/`, 1);
}

export function resolveFileUrl(filePath, { thumbnail = false } = {}) {
  if (!filePath) {
    return "";
  }

  if (/^https?:\/\//i.test(filePath)) {
    return thumbnail ? applyCloudinaryThumbnailTransform(filePath) : filePath;
  }

  const normalizedPath = filePath.startsWith("/") ? filePath : `/${filePath}`;
  return `${API_BASE_URL}${normalizedPath}`;
}

export function resolveResourceUrl(resource = {}) {
  if (resource.id) {
    return buildUrl(`/api/resources/${resource.id}/view`);
  }

  if (resource.external_url) {
    return normalizeExternalUrl(resource.external_url);
  }

  return resolveFileUrl(resource.file_path);
}

export function resolveResourceDownloadUrl(resource = {}) {
  if (!resource.id) {
    return resolveResourceUrl(resource);
  }

  return buildUrl(`/api/resources/${resource.id}/download`);
}

function getResourceDownloadName(resource = {}) {
  const fallbackName = resource.file_type === "image" ? "image" : "resource";
  const rawName = resource.original_filename || resource.title || fallbackName;
  return String(rawName).replace(/[\\/:*?"<>|]+/g, "-").trim() || fallbackName;
}

/**
 * Runs `refresh` on an interval, but skips ticks while the tab is hidden.
 * Keeps a page with several live sections from hammering the API in the
 * background (which also drains the user's phone battery and data plan).
 */
export function startLiveRefresh(refresh) {
  let pendingRefresh = false;

  const handleVisibility = () => {
    if (document.visibilityState !== "hidden" && pendingRefresh) {
      pendingRefresh = false;
      refresh();
    }
  };

  const run = () => {
    if (typeof document === "undefined" || document.visibilityState !== "hidden") {
      refresh();
      return;
    }

    // Remember that a tick was missed, and refresh as soon as the tab is
    // visible again instead of refetching in the background.
    pendingRefresh = true;
  };

  document.addEventListener("visibilitychange", handleVisibility);
  const intervalId = window.setInterval(run, LIVE_DATA_REFRESH_MS);

  return () => {
    window.clearInterval(intervalId);
    document.removeEventListener("visibilitychange", handleVisibility);
  };
}

function triggerBrowserDownload(url, filename) {
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = "noreferrer";
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

export function downloadResourceFile(resource = {}) {
  const downloadUrl = resolveResourceDownloadUrl(resource);
  const filename = getResourceDownloadName(resource);

  if (!downloadUrl) {
    return;
  }

  triggerBrowserDownload(downloadUrl, filename);
}
