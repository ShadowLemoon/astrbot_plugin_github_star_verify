/**
 * Cloudflare Worker GitHub OAuth verification service
 * for astrbot_plugin_github_star_verify.
 *
 * Read-only OAuth flow (scope=read:user):
 * - Confirms the user's real GitHub identity
 * - Checks whether the expected GitHub ID matches (when required)
 * - Checks whether the user has starred the target repository
 * - Never modifies repositories or auto-stars on the user's behalf
 */

const REPO_PATTERN = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const COMPACT_TOKEN_VERSION = 2;
const COMPACT_TAG_LEN = 16;
const USER_AGENT = "AstrBot-GitHub-Star-Verify";
const CSRF_COOKIE = "gh_verify_csrf";
const RECHECK_COOKIE = "gh_verify_recheck";
const MAX_POLL_SIDS = 50;

const encoder = new TextEncoder();
const decoder = new TextDecoder();

export function base64UrlEncode(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function base64UrlDecode(str) {
  if (typeof str !== "string" || !/^[A-Za-z0-9_-]+$/.test(str)) {
    throw new Error("Invalid base64url string");
  }
  const padded = str.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (str.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

async function importHmacKey(secret, usages) {
  return crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    usages
  );
}

async function importAesKey(secret) {
  const hash = await crypto.subtle.digest("SHA-256", encoder.encode(`${secret}:recheck-v1`));
  return crypto.subtle.importKey("raw", hash, { name: "AES-GCM" }, false, ["encrypt", "decrypt"]);
}

export async function signToken(payload, secret) {
  const body = base64UrlEncode(encoder.encode(JSON.stringify(payload)));
  const key = await importHmacKey(secret, ["sign"]);
  const sigBuffer = await crypto.subtle.sign("HMAC", key, encoder.encode(body));
  const sig = base64UrlEncode(new Uint8Array(sigBuffer));
  return `${body}.${sig}`;
}

function readUint48BE(bytes, offset) {
  let val = 0n;
  for (let i = 0; i < 6; i++) {
    val = (val << 8n) | BigInt(bytes[offset + i]);
  }
  return val.toString();
}

function timingSafeBytesEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a[i] ^ b[i];
  }
  return diff === 0;
}

export async function verifyCompactToken(token, secret) {
  if (typeof token !== "string" || !token || token.includes(".")) {
    return null;
  }
  try {
    const raw = base64UrlDecode(token);
    if (raw.length < 26 + COMPACT_TAG_LEN || raw[0] !== COMPACT_TOKEN_VERSION) {
      return null;
    }
    const body = raw.subarray(0, raw.length - COMPACT_TAG_LEN);
    const tag = raw.subarray(raw.length - COMPACT_TAG_LEN);
    const key = await importHmacKey(secret, ["sign"]);
    const fullMac = new Uint8Array(await crypto.subtle.sign("HMAC", key, body));
    const expectedTag = fullMac.subarray(0, COMPACT_TAG_LEN);
    if (!timingSafeBytesEqual(tag, expectedTag)) {
      return null;
    }

    const view = new DataView(body.buffer, body.byteOffset, body.byteLength);
    const flags = body[1];
    const exp = view.getUint32(2, false);
    const sid = base64UrlEncode(body.subarray(6, 12));
    const qq = readUint48BE(body, 12);
    const gid = readUint48BE(body, 18);
    const expLen = body[24];
    const expEnd = 25 + expLen;
    if (expEnd >= body.length) {
      return null;
    }
    const expected = decoder.decode(body.subarray(25, expEnd));
    const repoLen = body[expEnd];
    const repoStart = expEnd + 1;
    const repoEnd = repoStart + repoLen;
    if (repoEnd !== body.length) {
      return null;
    }
    const repo = decoder.decode(body.subarray(repoStart, repoEnd));
    return {
      sid,
      qq,
      gid,
      repo,
      expected,
      req_star: Boolean(flags & 0x01),
      exp,
    };
  } catch {
    return null;
  }
}

export async function verifyToken(token, secret) {
  if (typeof token !== "string" || !token) {
    return null;
  }
  if (!token.includes(".")) {
    return verifyCompactToken(token, secret);
  }
  const parts = token.split(".");
  if (parts.length !== 2) {
    return null;
  }
  const [body, sig] = parts;
  if (!body || !sig) {
    return null;
  }
  try {
    const key = await importHmacKey(secret, ["verify"]);
    const sigBytes = base64UrlDecode(sig);
    const valid = await crypto.subtle.verify("HMAC", key, sigBytes, encoder.encode(body));
    if (!valid) {
      return null;
    }
    const payload = JSON.parse(decoder.decode(base64UrlDecode(body)));
    if (!payload || typeof payload !== "object") {
      return null;
    }
    return payload;
  } catch {
    return null;
  }
}

async function encryptJson(obj, secret) {
  const key = await importAesKey(secret);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const plaintext = encoder.encode(JSON.stringify(obj));
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, plaintext)
  );
  return `${base64UrlEncode(iv)}.${base64UrlEncode(ciphertext)}`;
}

async function decryptJson(encoded, secret) {
  if (typeof encoded !== "string") {
    return null;
  }
  const parts = encoded.split(".");
  if (parts.length !== 2) {
    return null;
  }
  try {
    const key = await importAesKey(secret);
    const iv = base64UrlDecode(parts[0]);
    const ciphertext = base64UrlDecode(parts[1]);
    const plaintext = await crypto.subtle.decrypt({ name: "AES-GCM", iv }, key, ciphertext);
    return JSON.parse(decoder.decode(new Uint8Array(plaintext)));
  } catch {
    return null;
  }
}

async function verifyBearerSecret(request, expectedSecret) {
  if (!expectedSecret) {
    return false;
  }
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) {
    return false;
  }
  const provided = auth.slice("Bearer ".length).trim();
  if (!provided) {
    return false;
  }
  // Constant-time comparison via HMAC digest verification.
  const challenge = encoder.encode("astrbot-oauth-bearer-check");
  const keyA = await importHmacKey(expectedSecret, ["sign", "verify"]);
  const keyB = await importHmacKey(provided, ["sign"]);
  const sigB = await crypto.subtle.sign("HMAC", keyB, challenge);
  return crypto.subtle.verify("HMAC", keyA, sigB, challenge);
}

function randomNonce(byteLen = 16) {
  const bytes = crypto.getRandomValues(new Uint8Array(byteLen));
  return base64UrlEncode(bytes);
}

function parseCookies(request) {
  const header = request.headers.get("Cookie") || "";
  const result = {};
  for (const part of header.split(";")) {
    const idx = part.indexOf("=");
    if (idx === -1) continue;
    const name = part.slice(0, idx).trim();
    const val = part.slice(idx + 1).trim();
    if (name) {
      result[name] = val;
    }
  }
  return result;
}

function buildCookie(name, value, isSecure, maxAge = 600) {
  const attrs = [`${name}=${value}`, "HttpOnly", "SameSite=Lax", "Path=/", `Max-Age=${maxAge}`];
  if (isSecure) {
    attrs.push("Secure");
  }
  return attrs.join("; ");
}

function clearCookie(name, isSecure) {
  return buildCookie(name, "", isSecure, 0);
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function validateVerifyPayload(payload, nowSec) {
  if (!payload || typeof payload !== "object") {
    return "验证链接无效或已被篡改。";
  }
  const { sid, qq, gid, repo, exp } = payload;
  const requireStar = payload.req_star !== false;
  if (
    typeof sid !== "string" ||
    !sid ||
    typeof qq !== "string" ||
    !qq ||
    typeof gid !== "string" ||
    !gid ||
    typeof repo !== "string"
  ) {
    return "验证参数不完整或格式无效。";
  }
  if (requireStar) {
    if (!REPO_PATTERN.test(repo)) {
      return "验证参数缺少有效的目标仓库。";
    }
  } else if (repo !== "" && !REPO_PATTERN.test(repo)) {
    return "目标仓库格式无效。";
  }
  if (typeof exp !== "number" || exp <= nowSec) {
    return "验证链接已过期，请在群内重新获取或联系群管理员。";
  }
  return null;
}

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function htmlResponse(html, status = 200, cookies = []) {
  const headers = new Headers({
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
  });
  for (const cookie of cookies) {
    headers.append("Set-Cookie", cookie);
  }
  return new Response(html, { status, headers });
}

const ICONS = {
  github: `<svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"/></svg>`,
  check: `<svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor" aria-hidden="true"><path d="M8 16A8 8 0 1 1 8 0a8 8 0 0 1 0 16Zm3.78-9.72a.751.751 0 0 0-.018-1.042.751.751 0 0 0-1.042-.018L6.75 9.19 5.28 7.72a.751.751 0 0 0-1.042.018.751.751 0 0 0-.018 1.042l2 2a.75.75 0 0 0 1.06 0Z"/></svg>`,
  star: `<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="M8 .25a.75.75 0 0 1 .673.418l1.882 3.815 4.21.612a.75.75 0 0 1 .416 1.279l-3.046 2.97.719 4.192a.751.751 0 0 1-1.088.791L8 12.347l-3.766 1.98a.75.75 0 0 1-1.088-.79l.72-4.194L.818 6.374a.75.75 0 0 1 .416-1.28l4.21-.611L7.327.668A.75.75 0 0 1 8 .25Z"/></svg>`,
  alert: `<svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor" aria-hidden="true"><path d="M6.457 1.047c.659-1.234 2.427-1.234 3.086 0l6.082 11.378A1.75 1.75 0 0 1 14.082 15H1.918a1.75 1.75 0 0 1-1.543-2.575ZM8 5a.75.75 0 0 0-.75.75v2.5a.75.75 0 0 0 1.5 0v-2.5A.75.75 0 0 0 8 5Zm1 6a1 1 0 1 0-2 0 1 1 0 0 0 2 0Z"/></svg>`,
  refresh: `<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="M1.705 8.005a.75.75 0 0 1 .834.656 5.5 5.5 0 0 0 9.592 2.97l-1.204-1.204a.25.25 0 0 1 .177-.427h3.646a.25.25 0 0 1 .25.25v3.646a.25.25 0 0 1-.427.177l-1.38-1.38A7.002 7.002 0 0 1 1.05 8.84a.75.75 0 0 1 .656-.834ZM8 2.5a5.487 5.487 0 0 0-4.131 1.869l1.204 1.204A.25.25 0 0 1 4.896 6H1.25A.25.25 0 0 1 1 5.75V2.104a.25.25 0 0 1 .427-.177l1.38 1.38A7.002 7.002 0 0 1 14.95 7.16a.75.75 0 0 1-1.49.178A5.5 5.5 0 0 0 8 2.5Z"/></svg>`,
  external: `<svg viewBox="0 0 16 16" width="15" height="15" fill="currentColor" aria-hidden="true"><path d="M3.75 2h3.5a.75.75 0 0 1 0 1.5h-3.5a.25.25 0 0 0-.25.25v8.5c0 .138.112.25.25.25h8.5a.25.25 0 0 0 .25-.25v-3.5a.75.75 0 0 1 1.5 0v3.5A1.75 1.75 0 0 1 12.25 14h-8.5A1.75 1.75 0 0 1 2 12.25v-8.5C2 2.784 2.784 2 3.75 2Zm6.854-1h4.146a.25.25 0 0 1 .25.25v4.146a.25.25 0 0 1-.427.177L13.03 4.03 9.28 7.78a.751.751 0 0 1-1.042-.018.751.751 0 0 1-.018-1.042l3.75-3.75-1.543-1.543A.25.25 0 0 1 10.604 1Z"/></svg>`,
};

function renderSteps(activeStep) {
  if (!activeStep) return "";
  const labels = ["确认信息", "GitHub 授权", "完成解禁"];
  const items = labels
    .map((label, idx) => {
      const stepNum = idx + 1;
      const cls = stepNum < activeStep ? "done" : stepNum === activeStep ? "active" : "";
      return `<div class="step ${cls}"><span class="step-dot">${stepNum < activeStep ? "✓" : stepNum}</span><span>${label}</span></div>`;
    })
    .join(`<div class="step-line"></div>`);
  return `<div class="steps" aria-label="验证进度">${items}</div>`;
}

function renderPage({
  title,
  badge,
  badgeType = "info",
  heading,
  bodyHtml,
  actionsHtml = "",
  footer = "",
  step = 0,
}) {
  const iconMap = {
    info: ICONS.github,
    success: ICONS.check,
    warning: ICONS.star,
    error: ICONS.alert,
  };
  const iconSvg = iconMap[badgeType] || ICONS.github;
  return `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="color-scheme" content="light dark" />
  <title>${escapeHtml(title)}</title>
  <style>
    :root {
      --bg: #f4f6f9;
      --bg-dot: rgba(31, 35, 40, 0.06);
      --surface: #ffffff;
      --surface-subtle: #f6f8fa;
      --border: #d8dee4;
      --border-subtle: #eaeef2;
      --fg: #1f2328;
      --fg-muted: #59636e;
      --fg-subtle: #6e7781;
      --code-bg: #eff2f5;
      --shadow: 0 12px 32px rgba(31, 35, 40, 0.08), 0 1px 3px rgba(31, 35, 40, 0.05);
      --primary-bg: #1f2328;
      --primary-bg-hover: #0d1117;
      --primary-fg: #ffffff;
      --success-bg: #1f883d;
      --success-bg-hover: #1a7f37;
      --secondary-bg: #ffffff;
      --secondary-bg-hover: #f3f4f6;
      --accent-info: #0969da;
      --accent-info-bg: #ddf4ff;
      --accent-success: #1a7f37;
      --accent-success-bg: #dafbe1;
      --accent-warning: #9a6700;
      --accent-warning-bg: #fff8c5;
      --accent-error: #cf222e;
      --accent-error-bg: #ffebe9;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0d1117;
        --bg-dot: rgba(240, 246, 252, 0.055);
        --surface: #161b22;
        --surface-subtle: #0d1117;
        --border: #30363d;
        --border-subtle: #21262d;
        --fg: #e6edf3;
        --fg-muted: #9198a1;
        --fg-subtle: #7d8590;
        --code-bg: #21262d;
        --shadow: 0 16px 40px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(240, 246, 252, 0.04);
        --primary-bg: #f0f6fc;
        --primary-bg-hover: #ffffff;
        --primary-fg: #0d1117;
        --success-bg: #238636;
        --success-bg-hover: #2ea043;
        --secondary-bg: #21262d;
        --secondary-bg-hover: #30363d;
        --accent-info: #58a6ff;
        --accent-info-bg: rgba(56, 139, 253, 0.16);
        --accent-success: #3fb950;
        --accent-success-bg: rgba(46, 160, 67, 0.18);
        --accent-warning: #d29922;
        --accent-warning-bg: rgba(187, 128, 9, 0.18);
        --accent-error: #f85149;
        --accent-error-bg: rgba(248, 81, 73, 0.18);
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100dvh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px 16px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background-color: var(--bg);
      background-image: radial-gradient(var(--bg-dot) 1px, transparent 1px);
      background-size: 20px 20px;
      color: var(--fg);
      -webkit-font-smoothing: antialiased;
    }
    @keyframes rise {
      from { opacity: 0; transform: translateY(8px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .shell {
      width: 100%;
      max-width: 440px;
      animation: rise 0.28s cubic-bezier(0.16, 1, 0.3, 1);
    }
    .brand {
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      margin-bottom: 14px;
      font-size: 13px;
      font-weight: 600;
      color: var(--fg-muted);
      letter-spacing: 0.2px;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      overflow: hidden;
      box-shadow: var(--shadow);
    }
    .accent-bar {
      height: 4px;
      width: 100%;
    }
    .tone-info .accent-bar { background: linear-gradient(90deg, #0969da, #54aeff); }
    .tone-success .accent-bar { background: linear-gradient(90deg, #1f883d, #3fb950); }
    .tone-warning .accent-bar { background: linear-gradient(90deg, #bf8700, #e3b341); }
    .tone-error .accent-bar { background: linear-gradient(90deg, #cf222e, #f85149); }
    .card-body {
      padding: 24px 24px 22px;
    }
    .steps {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      margin-bottom: 18px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border-subtle);
      font-size: 12px;
      color: var(--fg-subtle);
    }
    .step {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
    }
    .step-dot {
      width: 18px;
      height: 18px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 11px;
      font-weight: 700;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      color: var(--fg-subtle);
    }
    .step.active { color: var(--fg); font-weight: 600; }
    .step.active .step-dot {
      background: var(--accent-info);
      border-color: var(--accent-info);
      color: #ffffff;
    }
    .step.done { color: var(--accent-success); }
    .step.done .step-dot {
      background: var(--accent-success);
      border-color: var(--accent-success);
      color: #ffffff;
    }
    .step-line {
      flex: 1;
      height: 1px;
      background: var(--border-subtle);
    }
    .header-row {
      display: flex;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
    }
    .status-icon {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    .tone-info .status-icon { background: var(--accent-info-bg); color: var(--accent-info); }
    .tone-success .status-icon { background: var(--accent-success-bg); color: var(--accent-success); }
    .tone-warning .status-icon { background: var(--accent-warning-bg); color: var(--accent-warning); }
    .tone-error .status-icon { background: var(--accent-error-bg); color: var(--accent-error); }
    .badge {
      display: inline-block;
      padding: 2px 9px;
      font-size: 11.5px;
      font-weight: 600;
      border-radius: 999px;
    }
    .tone-info .badge { background: var(--accent-info-bg); color: var(--accent-info); }
    .tone-success .badge { background: var(--accent-success-bg); color: var(--accent-success); }
    .tone-warning .badge { background: var(--accent-warning-bg); color: var(--accent-warning); }
    .tone-error .badge { background: var(--accent-error-bg); color: var(--accent-error); }
    h1 {
      margin: 0 0 10px;
      font-size: 20px;
      font-weight: 700;
      line-height: 1.3;
      letter-spacing: -0.01em;
    }
    p {
      margin: 0 0 12px;
      font-size: 14px;
      line-height: 1.6;
      color: var(--fg-muted);
    }
    .meta {
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 4px 14px;
      margin: 16px 0;
      font-size: 13px;
    }
    .meta-row {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 14px;
      padding: 9px 0;
      border-bottom: 1px solid var(--border-subtle);
    }
    .meta-row:last-child { border-bottom: none; }
    .meta-label { color: var(--fg-subtle); flex-shrink: 0; font-size: 12.5px; }
    .meta-value {
      font-weight: 600;
      color: var(--fg);
      word-break: break-all;
      text-align: right;
      font-variant-numeric: tabular-nums;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12.5px;
    }
    .actions {
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-top: 18px;
    }
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      width: 100%;
      min-height: 44px;
      padding: 10px 16px;
      border-radius: 10px;
      font-size: 14px;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
      border: 1px solid transparent;
      transition: transform 0.12s ease, background 0.15s ease, border-color 0.15s ease;
    }
    .btn:active { transform: scale(0.985); }
    .btn-primary {
      background: var(--primary-bg);
      color: var(--primary-fg);
    }
    .btn-primary:hover { background: var(--primary-bg-hover); }
    .btn-success {
      background: var(--success-bg);
      color: #ffffff;
    }
    .btn-success:hover { background: var(--success-bg-hover); }
    .btn-secondary {
      background: var(--secondary-bg);
      color: var(--fg);
      border-color: var(--border);
    }
    .btn-secondary:hover { background: var(--secondary-bg-hover); }
    .btn[disabled] { opacity: 0.65; cursor: wait; }
    .hint {
      margin-top: 18px;
      padding-top: 13px;
      border-top: 1px solid var(--border-subtle);
      font-size: 12px;
      color: var(--fg-subtle);
      line-height: 1.55;
      text-align: center;
    }
    code {
      background: var(--code-bg);
      color: var(--fg);
      padding: 2px 6px;
      border-radius: 6px;
      font-size: 12.5px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }
  </style>
</head>
<body>
  <div class="shell">
    <div class="brand">${ICONS.github}<span>GitHub Verify</span></div>
    <main class="card tone-${escapeHtml(badgeType)}">
      <div class="accent-bar"></div>
      <div class="card-body">
        ${renderSteps(step)}
        <div class="header-row">
          <div class="status-icon">${iconSvg}</div>
          <div class="badge">${escapeHtml(badge)}</div>
        </div>
        <h1>${escapeHtml(heading)}</h1>
        ${bodyHtml}
        ${actionsHtml ? `<div class="actions">${actionsHtml}</div>` : ""}
        ${footer ? `<div class="hint">${footer}</div>` : ""}
      </div>
    </main>
  </div>
</body>
</html>`;
}

function renderMetaBox(rows) {
  const items = rows
    .filter(([, val]) => val !== undefined && val !== null && val !== "")
    .map(
      ([label, val]) =>
        `<div class="meta-row"><span class="meta-label">${escapeHtml(label)}</span><span class="meta-value">${escapeHtml(val)}</span></div>`
    )
    .join("");
  return `<div class="meta">${items}</div>`;
}

async function checkUserStarred(accessToken, repo, fetchImpl) {
  const [owner, repoName] = repo.split("/");
  const resp = await fetchImpl(
    `https://api.github.com/user/starred/${encodeURIComponent(owner)}/${encodeURIComponent(repoName)}`,
    {
      method: "GET",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
      },
    }
  );
  if (resp.status === 204) {
    return { ok: true, starred: true };
  }
  if (resp.status === 404) {
    return { ok: true, starred: false };
  }
  return { ok: false, status: resp.status };
}

function formatRemainingDuration(seconds) {
  const totalMinutes = Math.max(1, Math.ceil(seconds / 60));
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours > 0 && minutes > 0) {
    return `约 ${hours} 小时 ${minutes} 分钟`;
  }
  if (hours > 0) {
    return `约 ${hours} 小时`;
  }
  return `约 ${minutes} 分钟`;
}

async function storeVerifiedResult(env, payload, githubLogin, githubId, nowSec, starred = true) {
  const remaining = Math.max(0, payload.exp - nowSec);
  const ttl = Math.max(600, Math.min(remaining + 300, 86400));
  const record = {
    status: "verified",
    sid: payload.sid,
    qq: payload.qq,
    gid: payload.gid,
    repo: payload.repo,
    github_login: githubLogin,
    github_id: String(githubId),
    starred: Boolean(starred),
    verified_at: nowSec,
  };
  await env.VERIFY_KV.put(`verified:${payload.sid}`, JSON.stringify(record), {
    expirationTtl: ttl,
  });
  return record;
}

function renderSuccessPage(payload, githubLogin, options = {}) {
  const requireStar = payload.req_star !== false;
  const hasRepo = Boolean(payload.repo);
  const starred = options.starred !== undefined ? Boolean(options.starred) : false;
  const metaRows = [
    ["QQ 号", payload.qq],
    ["GitHub 账号", githubLogin],
  ];
  if (hasRepo) {
    metaRows.push(["目标仓库", payload.repo]);
    metaRows.push(["Star 状态", requireStar ? "已 Star" : starred ? "已 Star" : "不强制要求"]);
  }
  const meta = renderMetaBox(metaRows);
  const repoUrl = hasRepo ? `https://github.com/${payload.repo}` : "";
  const summary =
    requireStar && hasRepo
      ? `<p>已验证 GitHub 账号 <code>${escapeHtml(githubLogin)}</code>，且已 Star 目标仓库。</p>`
      : `<p>已验证 GitHub 账号 <code>${escapeHtml(githubLogin)}</code>。</p>`;
  const actions =
    !requireStar && hasRepo && !starred
      ? `<a class="btn btn-secondary" href="${escapeHtml(repoUrl)}" target="_blank" rel="noopener noreferrer">${ICONS.external}前往 GitHub 查看仓库（可选）</a>`
      : "";
  const footer =
    requireStar || hasRepo
      ? "仅申请 read:user 只读权限用于验证身份与 Star 状态。"
      : "仅申请 read:user 只读权限用于验证 GitHub 身份。";
  return renderPage({
    title: "GitHub 验证成功",
    badge: "验证成功",
    badgeType: "success",
    heading: "GitHub 验证成功",
    bodyHtml: `${summary}${meta}<p>机器人将在几秒内自动解除禁言并完成 QQ 绑定，现在可以返回群聊。</p>`,
    actionsHtml: actions,
    footer,
    step: 3,
  });
}

function buildRetryPath(rawToken) {
  if (!rawToken) return "/";
  return rawToken.includes(".")
    ? `/auth?token=${encodeURIComponent(rawToken)}`
    : `/a/${encodeURIComponent(rawToken)}`;
}

function renderNotStarredPage(payload, githubLogin, rawToken, isRecheck = false) {
  const repoUrl = `https://github.com/${payload.repo}`;
  const meta = renderMetaBox([
    ["QQ 号", payload.qq],
    ["当前 GitHub", githubLogin],
    ["目标仓库", payload.repo],
  ]);
  const notice = isRecheck
    ? `<p>仍未检测到 <code>${escapeHtml(githubLogin)}</code> 对目标仓库的 Star，请确认已点亮 Star 后重试。</p>`
    : `<p>已确认 GitHub 账号 <code>${escapeHtml(githubLogin)}</code>，但未检测到你 Star 过目标仓库。请先前往 GitHub 点亮 Star，然后点击下方按钮重新检查。</p>`;
  const actions = `
    <a class="btn btn-primary" href="${escapeHtml(repoUrl)}" target="_blank" rel="noopener noreferrer">${ICONS.star}前往 GitHub 点亮 Star</a>
    <form method="POST" action="/recheck" style="margin:0;" onsubmit="var b=this.querySelector('button');if(b){b.disabled=true;b.textContent='正在检查...';}">
      <input type="hidden" name="token" value="${escapeHtml(rawToken)}" />
      <button type="submit" class="btn btn-success">${ICONS.refresh}我已 Star，重新检查</button>
    </form>
  `;
  return renderPage({
    title: "未 Star 仓库",
    badge: "未 Star 仓库",
    badgeType: "warning",
    heading: "尚未 Star 目标仓库",
    bodyHtml: `${notice}${meta}`,
    actionsHtml: actions,
    footer: "系统不会自动代点 Star，请手动操作。",
    step: 2,
  });
}

function renderMismatchPage(payload, actualLogin, rawToken) {
  const meta = renderMetaBox([
    ["QQ 号", payload.qq],
    ["入群申请账号", payload.expected],
    ["当前登录账号", actualLogin],
  ]);
  const actions = `
    <a class="btn btn-primary" href="${escapeHtml(buildRetryPath(rawToken))}">${ICONS.refresh}重新验证</a>
    <a class="btn btn-secondary" href="https://github.com/logout" target="_blank" rel="noopener noreferrer">${ICONS.external}退出当前 GitHub 账号</a>
  `;
  return renderPage({
    title: "账号不匹配",
    badge: "账号不匹配",
    badgeType: "error",
    heading: "GitHub 账号不一致",
    bodyHtml: `<p>入群申请填写的是 <code>${escapeHtml(payload.expected)}</code>，当前登录的是 <code>${escapeHtml(actualLogin)}</code>，请切换账号后重新验证。</p>${meta}`,
    actionsHtml: actions,
    footer: "如浏览器已登录其他账号，请先退出后再重新验证。",
    step: 2,
  });
}

export async function handleRequest(request, env, deps = {}) {
  const fetchImpl = deps.fetch || globalThis.fetch.bind(globalThis);
  const nowSec = deps.now ? deps.now() : Math.floor(Date.now() / 1000);
  const url = new URL(request.url);
  const isSecure = url.protocol === "https:";
  const path = url.pathname;

  // Public health endpoint.
  if (path === "/health" && request.method === "GET") {
    return jsonResponse({ ok: true, service: "github-star-verify-oauth" });
  }

  // Authenticated plugin-to-worker API endpoints.
  if (path.startsWith("/api/")) {
    const authed = await verifyBearerSecret(request, env.OAUTH_SECRET);
    if (!authed) {
      return jsonResponse({ ok: false, error: "unauthorized" }, 401);
    }

    if (path === "/api/ping" && request.method === "GET") {
      return jsonResponse({
        ok: true,
        kv_bound: Boolean(env.VERIFY_KV),
        github_oauth_configured: Boolean(env.GITHUB_CLIENT_ID && env.GITHUB_CLIENT_SECRET),
      });
    }

    if (!env.VERIFY_KV) {
      return jsonResponse({ ok: false, error: "kv_not_configured" }, 500);
    }

    if (path === "/api/poll" && request.method === "POST") {
      let body;
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: "invalid_json" }, 400);
      }
      const sids = Array.isArray(body?.sids)
        ? body.sids.filter((s) => typeof s === "string" && s.length > 0 && s.length <= 128).slice(0, MAX_POLL_SIDS)
        : [];
      const results = {};
      await Promise.all(
        sids.map(async (sid) => {
          const raw = await env.VERIFY_KV.get(`verified:${sid}`);
          if (raw) {
            try {
              results[sid] = JSON.parse(raw);
            } catch {
              // Ignore corrupted KV entry.
            }
          }
        })
      );
      return jsonResponse({ ok: true, results });
    }

    if (path === "/api/ack" && request.method === "POST") {
      let body;
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: "invalid_json" }, 400);
      }
      const sids = Array.isArray(body?.sids)
        ? body.sids
        : typeof body?.sid === "string"
          ? [body.sid]
          : [];
      const cleanSids = sids
        .filter((s) => typeof s === "string" && s.length > 0 && s.length <= 128)
        .slice(0, MAX_POLL_SIDS);
      await Promise.all(cleanSids.map((sid) => env.VERIFY_KV.delete(`verified:${sid}`)));
      return jsonResponse({ ok: true, deleted: cleanSids.length });
    }

    return jsonResponse({ ok: false, error: "not_found" }, 404);
  }

  // Ensure server secrets/bindings exist for interactive OAuth routes.
  if (!env.OAUTH_SECRET || !env.GITHUB_CLIENT_ID || !env.GITHUB_CLIENT_SECRET || !env.VERIFY_KV) {
    return htmlResponse(
      renderPage({
        title: "服务未配置完成",
        badge: "配置错误",
        badgeType: "error",
        heading: "OAuth 验证服务配置不完整",
        bodyHtml: "<p>管理员尚未完成 Cloudflare Worker 环境变量或 KV 绑定配置，请联系群管理员处理。</p>",
      }),
      500
    );
  }

  // Landing page: GET /a/<compact_token> or legacy GET /auth?token=...
  const isCompactLanding = path.startsWith("/a/") && request.method === "GET";
  if (isCompactLanding || (path === "/auth" && request.method === "GET")) {
    const rawToken = isCompactLanding
      ? decodeURIComponent(path.slice("/a/".length)).trim()
      : url.searchParams.get("token") || "";
    const payload = await verifyToken(rawToken, env.OAUTH_SECRET);
    const err = validateVerifyPayload(payload, nowSec);
    if (err) {
      return htmlResponse(
        renderPage({
          title: "验证链接无效",
          badge: "链接无效",
          badgeType: "error",
          heading: "无法开始验证",
          bodyHtml: `<p>${escapeHtml(err)}</p>`,
        }),
        400
      );
    }

    // If already verified in KV, show success directly.
    const existing = await env.VERIFY_KV.get(`verified:${payload.sid}`);
    if (existing) {
      try {
        const parsed = JSON.parse(existing);
        return htmlResponse(
          renderSuccessPage(payload, parsed.github_login || payload.expected || "", {
            starred: parsed.starred,
          })
        );
      } catch {
        // Continue to normal flow if corrupted.
      }
    }

    const requireStar = payload.req_star !== false;
    const hasRepo = Boolean(payload.repo);
    const remainingText = formatRemainingDuration(payload.exp - nowSec);
    const metaRows = [["QQ 号", payload.qq]];
    if (hasRepo) {
      metaRows.push(["目标仓库", payload.repo]);
      metaRows.push(["Star 要求", requireStar ? "需要已 Star" : "不强制要求"]);
    }
    metaRows.push(["指定 GitHub 账号", payload.expected || "无限制"]);
    metaRows.push(["剩余有效期", remainingText]);
    const meta = renderMetaBox(metaRows);
    const expectedNote = payload.expected
      ? `<p>请使用入群申请填写的 GitHub 账号 <code>${escapeHtml(payload.expected)}</code> 登录。</p>`
      : "<p>请登录你的 GitHub 账号完成验证。</p>";
    const footer =
      requireStar || hasRepo
        ? "仅申请 read:user 只读权限用于验证身份与 Star 状态。"
        : "仅申请 read:user 只读权限用于验证 GitHub 身份。";

    return htmlResponse(
      renderPage({
        title: "GitHub 验证",
        badge: "GitHub 验证",
        badgeType: "info",
        heading: "GitHub 账号验证",
        bodyHtml: `${expectedNote}${meta}`,
        actionsHtml: `<a class="btn btn-primary" href="/auth/start?token=${encodeURIComponent(rawToken)}">${ICONS.github}登录 GitHub</a>`,
        footer,
        step: 1,
      })
    );
  }

  // OAuth start redirect: GET /auth/start?token=...
  if (path === "/auth/start" && request.method === "GET") {
    const rawToken = url.searchParams.get("token") || "";
    const payload = await verifyToken(rawToken, env.OAUTH_SECRET);
    const err = validateVerifyPayload(payload, nowSec);
    if (err) {
      return htmlResponse(
        renderPage({
          title: "验证链接无效",
          badge: "链接无效",
          badgeType: "error",
          heading: "无法发起 GitHub 授权",
          bodyHtml: `<p>${escapeHtml(err)}</p>`,
        }),
        400
      );
    }

    const csrf = randomNonce(16);
    const state = await signToken(
      { token: rawToken, csrf, exp: Math.min(payload.exp, nowSec + 600) },
      env.OAUTH_SECRET
    );
    const redirectUri = `${url.origin}/callback`;
    const authUrl = new URL("https://github.com/login/oauth/authorize");
    authUrl.searchParams.set("client_id", env.GITHUB_CLIENT_ID);
    authUrl.searchParams.set("redirect_uri", redirectUri);
    authUrl.searchParams.set("scope", "read:user");
    authUrl.searchParams.set("state", state);

    return new Response(null, {
      status: 302,
      headers: {
        Location: authUrl.toString(),
        "Set-Cookie": buildCookie(CSRF_COOKIE, csrf, isSecure, 600),
        "Cache-Control": "no-store",
      },
    });
  }

  // GitHub OAuth callback: GET /callback?code=...&state=...
  if (path === "/callback" && request.method === "GET") {
    const oauthError = url.searchParams.get("error");
    if (oauthError) {
      return htmlResponse(
        renderPage({
          title: "授权已取消",
          badge: "未完成授权",
          badgeType: "warning",
          heading: "你取消了 GitHub 授权",
          bodyHtml: "<p>如需完成入群验证并解除禁言，请重新打开群内的验证链接并同意只读授权。</p>",
        }),
        400,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    const code = url.searchParams.get("code") || "";
    const rawState = url.searchParams.get("state") || "";
    const stateObj = await verifyToken(rawState, env.OAUTH_SECRET);
    const cookies = parseCookies(request);

    if (
      !code ||
      !stateObj ||
      typeof stateObj.token !== "string" ||
      typeof stateObj.csrf !== "string" ||
      typeof stateObj.exp !== "number" ||
      stateObj.exp <= nowSec ||
      !cookies[CSRF_COOKIE] ||
      cookies[CSRF_COOKIE] !== stateObj.csrf
    ) {
      return htmlResponse(
        renderPage({
          title: "验证状态无效",
          badge: "校验失败",
          badgeType: "error",
          heading: "OAuth 回调校验失败或已过期",
          bodyHtml: "<p>请返回 QQ 群重新点击验证链接，并在同一浏览器中完成登录授权。</p>",
        }),
        400,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    const payload = await verifyToken(stateObj.token, env.OAUTH_SECRET);
    const payloadErr = validateVerifyPayload(payload, nowSec);
    if (payloadErr) {
      return htmlResponse(
        renderPage({
          title: "验证链接已失效",
          badge: "链接失效",
          badgeType: "error",
          heading: "验证会话已过期",
          bodyHtml: `<p>${escapeHtml(payloadErr)}</p>`,
        }),
        400,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    const retryHref = buildRetryPath(stateObj.token);

    // Exchange code for access token.
    const tokenResp = await fetchImpl("https://github.com/login/oauth/access_token", {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
      },
      body: JSON.stringify({
        client_id: env.GITHUB_CLIENT_ID,
        client_secret: env.GITHUB_CLIENT_SECRET,
        code,
        redirect_uri: `${url.origin}/callback`,
      }),
    });

    if (!tokenResp.ok) {
      return htmlResponse(
        renderPage({
          title: "GitHub 授权失败",
          badge: "请求失败",
          badgeType: "error",
          heading: "无法换取 GitHub 访问令牌",
          bodyHtml: "<p>与 GitHub 通信失败，请稍后重新点击验证链接重试。</p>",
          actionsHtml: `<a class="btn btn-primary" href="${escapeHtml(retryHref)}">${ICONS.refresh}重新尝试</a>`,
        }),
        502,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    const tokenData = await tokenResp.json();
    const accessToken = tokenData?.access_token;
    if (!accessToken) {
      return htmlResponse(
        renderPage({
          title: "GitHub 授权失败",
          badge: "授权失效",
          badgeType: "error",
          heading: "GitHub 授权码无效或已使用",
          bodyHtml: "<p>请重新点击下方按钮发起验证。</p>",
          actionsHtml: `<a class="btn btn-primary" href="${escapeHtml(retryHref)}">${ICONS.refresh}重新验证</a>`,
        }),
        400,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    // Fetch authenticated GitHub user identity.
    const userResp = await fetchImpl("https://api.github.com/user", {
      method: "GET",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        Accept: "application/vnd.github+json",
        "User-Agent": USER_AGENT,
      },
    });
    if (!userResp.ok) {
      return htmlResponse(
        renderPage({
          title: "读取用户信息失败",
          badge: "API 错误",
          badgeType: "error",
          heading: "无法读取你的 GitHub 账号信息",
          bodyHtml: "<p>GitHub API 暂时不可用，请稍后重试。</p>",
          actionsHtml: `<a class="btn btn-primary" href="${escapeHtml(retryHref)}">${ICONS.refresh}重新尝试</a>`,
        }),
        502,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    const userData = await userResp.json();
    const login = userData?.login;
    const githubId = userData?.id;
    if (!login || !githubId) {
      return htmlResponse(
        renderPage({
          title: "读取用户信息失败",
          badge: "数据异常",
          badgeType: "error",
          heading: "未能获取到有效的 GitHub 用户名",
          bodyHtml: "<p>请稍后重新尝试验证。</p>",
        }),
        502,
        [clearCookie(CSRF_COOKIE, isSecure)]
      );
    }

    // Enforce expected GitHub ID match when join request recorded one.
    if (payload.expected && login.toLowerCase() !== String(payload.expected).toLowerCase()) {
      return htmlResponse(
        renderMismatchPage(payload, login, stateObj.token),
        403,
        [clearCookie(CSRF_COOKIE, isSecure), clearCookie(RECHECK_COOKIE, isSecure)]
      );
    }

    // Check Star status (read-only). When req_star is false and no repo is set, skip Star check completely.
    const requireStar = payload.req_star !== false;
    const hasRepo = Boolean(payload.repo);
    let isStarred = false;
    if (requireStar) {
      const starResult = await checkUserStarred(accessToken, payload.repo, fetchImpl);
      if (!starResult.ok) {
        return htmlResponse(
          renderPage({
            title: "检查 Star 状态失败",
            badge: "API 错误",
            badgeType: "error",
            heading: "暂时无法检查仓库 Star 状态",
            bodyHtml: `<p>GitHub API 返回异常状态码（${escapeHtml(starResult.status)}），请稍后重试。</p>`,
            actionsHtml: `<a class="btn btn-primary" href="${escapeHtml(retryHref)}">${ICONS.refresh}重新验证</a>`,
          }),
          502,
          [clearCookie(CSRF_COOKIE, isSecure)]
        );
      }

      if (!starResult.starred) {
        const recheckCookieVal = await encryptJson(
          {
            access_token: accessToken,
            login,
            github_id: String(githubId),
            token: stateObj.token,
            exp: Math.min(payload.exp, nowSec + 600),
          },
          env.OAUTH_SECRET
        );
        return htmlResponse(
          renderNotStarredPage(payload, login, stateObj.token, false),
          200,
          [
            clearCookie(CSRF_COOKIE, isSecure),
            buildCookie(RECHECK_COOKIE, recheckCookieVal, isSecure, 600),
          ]
        );
      }
      isStarred = true;
    } else if (hasRepo) {
      try {
        const optionalStar = await checkUserStarred(accessToken, payload.repo, fetchImpl);
        isStarred = Boolean(optionalStar.ok && optionalStar.starred);
      } catch {
        isStarred = false;
      }
    }

    await storeVerifiedResult(env, payload, login, githubId, nowSec, isStarred);
    return htmlResponse(
      renderSuccessPage(payload, login, { starred: isStarred }),
      200,
      [clearCookie(CSRF_COOKIE, isSecure), clearCookie(RECHECK_COOKIE, isSecure)]
    );
  }

  // One-click recheck after user stars the repository: POST /recheck
  if (path === "/recheck" && request.method === "POST") {
    const cookies = parseCookies(request);
    const recheckData = await decryptJson(cookies[RECHECK_COOKIE], env.OAUTH_SECRET);

    let fallbackToken = "";
    try {
      const formData = await request.formData();
      fallbackToken = String(formData.get("token") || "");
    } catch {
      // Ignore form parse failures.
    }

    if (!recheckData || typeof recheckData.exp !== "number" || recheckData.exp <= nowSec) {
      const retryUrl = fallbackToken ? buildRetryPath(fallbackToken) : "";
      return htmlResponse(
        renderPage({
          title: "检查会话已过期",
          badge: "需要重新授权",
          badgeType: "warning",
          heading: "快捷复查凭证已过期",
          bodyHtml: "<p>请重新点击验证按钮确认 GitHub 登录状态与 Star 状态。</p>",
          actionsHtml: retryUrl
            ? `<a class="btn btn-primary" href="${escapeHtml(retryUrl)}">${ICONS.refresh}重新验证</a>`
            : "",
        }),
        400,
        [clearCookie(RECHECK_COOKIE, isSecure)]
      );
    }

    const payload = await verifyToken(recheckData.token, env.OAUTH_SECRET);
    const payloadErr = validateVerifyPayload(payload, nowSec);
    if (payloadErr) {
      return htmlResponse(
        renderPage({
          title: "验证链接已失效",
          badge: "链接失效",
          badgeType: "error",
          heading: "验证已超时",
          bodyHtml: `<p>${escapeHtml(payloadErr)}</p>`,
        }),
        400,
        [clearCookie(RECHECK_COOKIE, isSecure)]
      );
    }

    const starResult = await checkUserStarred(recheckData.access_token, payload.repo, fetchImpl);
    if (!starResult.ok) {
      return htmlResponse(
        renderPage({
          title: "复查失败",
          badge: "API 错误",
          badgeType: "error",
          heading: "暂时无法检查 Star 状态",
          bodyHtml: `<p>GitHub API 返回异常状态码（${escapeHtml(starResult.status)}），请稍后再试。</p>`,
          actionsHtml: `<a class="btn btn-primary" href="${escapeHtml(buildRetryPath(recheckData.token))}">${ICONS.refresh}重新验证</a>`,
        }),
        502
      );
    }

    if (!starResult.starred) {
      return htmlResponse(
        renderNotStarredPage(payload, recheckData.login, recheckData.token, true),
        200
      );
    }

    await storeVerifiedResult(env, payload, recheckData.login, recheckData.github_id, nowSec, true);
    return htmlResponse(
      renderSuccessPage(payload, recheckData.login, { starred: true }),
      200,
      [clearCookie(RECHECK_COOKIE, isSecure)]
    );
  }

  return htmlResponse(
    renderPage({
      title: "GitHub Star Verify OAuth",
      badge: "OAuth Service",
      badgeType: "info",
      heading: "AstrBot GitHub Star 验证服务",
      bodyHtml: "<p>请通过 QQ 群内机器人发送的专属验证链接访问本服务。</p>",
    }),
    path === "/" ? 200 : 404
  );
}

export default {
  async fetch(request, env) {
    return handleRequest(request, env);
  },
};
