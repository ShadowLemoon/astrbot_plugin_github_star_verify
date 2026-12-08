import assert from "node:assert/strict";
import test from "node:test";
import { handleRequest, signToken, verifyToken } from "../src/index.js";

class MockKV {
  constructor() {
    this.store = new Map();
  }
  async get(key) {
    return this.store.has(key) ? this.store.get(key) : null;
  }
  async put(key, value) {
    this.store.set(key, String(value));
  }
  async delete(key) {
    this.store.delete(key);
  }
}

function makeEnv(kv = new MockKV()) {
  return {
    OAUTH_SECRET: "super-secret-shared-key-123456",
    GITHUB_CLIENT_ID: "gh-client-id",
    GITHUB_CLIENT_SECRET: "gh-client-secret",
    VERIFY_KV: kv,
  };
}

function extractCookies(response) {
  const setCookies = response.headers.getSetCookie
    ? response.headers.getSetCookie()
    : [response.headers.get("Set-Cookie")].filter(Boolean);
  const pairs = [];
  for (const raw of setCookies) {
    const first = raw.split(";")[0];
    if (first && !first.endsWith("=")) {
      pairs.push(first);
    }
  }
  return pairs.join("; ");
}

test("signToken and verifyToken roundtrip and reject tampering", async () => {
  const secret = "test-secret";
  const payload = { sid: "s1", qq: "10001", gid: "20002", repo: "AstrBotDevs/AstrBot", expected: "OctoCat", exp: 9999999999 };
  const token = await signToken(payload, secret);
  const verified = await verifyToken(token, secret);
  assert.deepEqual(verified, payload);

  assert.equal(await verifyToken(token + "x", secret), null);
  assert.equal(await verifyToken(token, "wrong-secret"), null);
});

test("full OAuth happy path: landing -> start -> callback -> poll -> ack", async () => {
  const env = makeEnv();
  const now = 1_700_000_000;
  const payload = {
    sid: "sid-happy",
    qq: "123456",
    gid: "999888",
    repo: "AstrBotDevs/AstrBot",
    expected: "octocat",
    exp: now + 600,
  };
  const token = await signToken(payload, env.OAUTH_SECRET);

  // 1. Landing page
  const landingResp = await handleRequest(
    new Request(`https://verify.example.com/auth?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  assert.equal(landingResp.status, 200);
  const landingHtml = await landingResp.text();
  assert.match(landingHtml, /octocat/);
  assert.match(landingHtml, /AstrBotDevs\/AstrBot/);

  // 2. OAuth start redirect + CSRF cookie
  const startResp = await handleRequest(
    new Request(`https://verify.example.com/auth/start?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  assert.equal(startResp.status, 302);
  const loc = new URL(startResp.headers.get("Location"));
  assert.equal(loc.origin, "https://github.com");
  assert.equal(loc.searchParams.get("scope"), "read:user");
  const state = loc.searchParams.get("state");
  const csrfCookie = extractCookies(startResp);
  assert.ok(csrfCookie.includes("gh_verify_csrf="));

  // 3. Callback with matching GitHub login (different casing) and starred repo
  const mockFetch = async (url) => {
    if (url === "https://github.com/login/oauth/access_token") {
      return new Response(JSON.stringify({ access_token: "gho_test_token" }), { status: 200 });
    }
    if (url === "https://api.github.com/user") {
      return new Response(JSON.stringify({ login: "OctoCat", id: 42 }), { status: 200 });
    }
    if (url === "https://api.github.com/user/starred/AstrBotDevs/AstrBot") {
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  const cbResp = await handleRequest(
    new Request(`https://verify.example.com/callback?code=abc&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: csrfCookie },
    }),
    env,
    { fetch: mockFetch, now: () => now }
  );
  assert.equal(cbResp.status, 200);
  const cbHtml = await cbResp.text();
  assert.match(cbHtml, /验证成功/);

  // 4. Plugin polls /api/poll
  const pollResp = await handleRequest(
    new Request("https://verify.example.com/api/poll", {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.OAUTH_SECRET}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ sids: ["sid-happy", "sid-unknown"] }),
    }),
    env,
    { now: () => now }
  );
  assert.equal(pollResp.status, 200);
  const pollData = await pollResp.json();
  assert.equal(pollData.results["sid-happy"].github_login, "OctoCat");
  assert.equal(pollData.results["sid-happy"].qq, "123456");
  assert.equal(pollData.results["sid-unknown"], undefined);

  // 5. Plugin acks /api/ack and KV entry is deleted
  const ackResp = await handleRequest(
    new Request("https://verify.example.com/api/ack", {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.OAUTH_SECRET}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ sids: ["sid-happy"] }),
    }),
    env,
    { now: () => now }
  );
  assert.equal(ackResp.status, 200);
  assert.equal(await env.VERIFY_KV.get("verified:sid-happy"), null);
});

test("rejects mismatched GitHub account when join request recorded expected ID", async () => {
  const env = makeEnv();
  const now = 1_700_000_000;
  const token = await signToken(
    { sid: "sid-mismatch", qq: "111", gid: "222", repo: "AstrBotDevs/AstrBot", expected: "alice", exp: now + 600 },
    env.OAUTH_SECRET
  );

  const startResp = await handleRequest(
    new Request(`https://verify.example.com/auth/start?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  const state = new URL(startResp.headers.get("Location")).searchParams.get("state");
  const csrfCookie = extractCookies(startResp);

  const mockFetch = async (url) => {
    if (url === "https://github.com/login/oauth/access_token") {
      return new Response(JSON.stringify({ access_token: "gho_bob" }), { status: 200 });
    }
    if (url === "https://api.github.com/user") {
      return new Response(JSON.stringify({ login: "bob", id: 99 }), { status: 200 });
    }
    throw new Error(`Should not check star on mismatch: ${url}`);
  };

  const cbResp = await handleRequest(
    new Request(`https://verify.example.com/callback?code=abc&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: csrfCookie },
    }),
    env,
    { fetch: mockFetch, now: () => now }
  );
  assert.equal(cbResp.status, 403);
  const html = await cbResp.text();
  assert.match(html, /alice/);
  assert.match(html, /bob/);
  assert.equal(await env.VERIFY_KV.get("verified:sid-mismatch"), null);
});

test("not-starred flow provides repo link and supports one-click recheck", async () => {
  const env = makeEnv();
  const now = 1_700_000_000;
  const token = await signToken(
    { sid: "sid-recheck", qq: "333", gid: "444", repo: "AstrBotDevs/AstrBot", expected: "", exp: now + 600 },
    env.OAUTH_SECRET
  );

  const startResp = await handleRequest(
    new Request(`https://verify.example.com/auth/start?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  const state = new URL(startResp.headers.get("Location")).searchParams.get("state");
  const csrfCookie = extractCookies(startResp);

  let starred = false;
  const mockFetch = async (url) => {
    if (url === "https://github.com/login/oauth/access_token") {
      return new Response(JSON.stringify({ access_token: "gho_user" }), { status: 200 });
    }
    if (url === "https://api.github.com/user") {
      return new Response(JSON.stringify({ login: "charlie", id: 77 }), { status: 200 });
    }
    if (url === "https://api.github.com/user/starred/AstrBotDevs/AstrBot") {
      return new Response(null, { status: starred ? 204 : 404 });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  // First callback: not starred yet
  const cbResp = await handleRequest(
    new Request(`https://verify.example.com/callback?code=abc&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: csrfCookie },
    }),
    env,
    { fetch: mockFetch, now: () => now }
  );
  assert.equal(cbResp.status, 200);
  const cbHtml = await cbResp.text();
  assert.match(cbHtml, /https:\/\/github\.com\/AstrBotDevs\/AstrBot/);
  assert.match(cbHtml, /重新检查/);
  assert.equal(await env.VERIFY_KV.get("verified:sid-recheck"), null);

  const recheckCookie = extractCookies(cbResp);
  assert.ok(recheckCookie.includes("gh_verify_recheck="));

  // User clicks recheck before starring -> still not starred
  const form1 = new FormData();
  form1.set("token", token);
  const recheck1 = await handleRequest(
    new Request("https://verify.example.com/recheck", {
      method: "POST",
      headers: { Cookie: recheckCookie },
      body: form1,
    }),
    env,
    { fetch: mockFetch, now: () => now + 10 }
  );
  assert.equal(recheck1.status, 200);
  assert.match(await recheck1.text(), /仍未检测到/);
  assert.equal(await env.VERIFY_KV.get("verified:sid-recheck"), null);

  // User stars repo and clicks recheck -> succeeds!
  starred = true;
  const form2 = new FormData();
  form2.set("token", token);
  const recheck2 = await handleRequest(
    new Request("https://verify.example.com/recheck", {
      method: "POST",
      headers: { Cookie: recheckCookie },
      body: form2,
    }),
    env,
    { fetch: mockFetch, now: () => now + 20 }
  );
  assert.equal(recheck2.status, 200);
  assert.match(await recheck2.text(), /验证成功/);
  const stored = JSON.parse(await env.VERIFY_KV.get("verified:sid-recheck"));
  assert.equal(stored.github_login, "charlie");
});

test("API routes enforce bearer secret authentication", async () => {
  const env = makeEnv();
  const resp = await handleRequest(
    new Request("https://verify.example.com/api/ping", {
      headers: { Authorization: "Bearer wrong-secret" },
    }),
    env
  );
  assert.equal(resp.status, 401);

  const okResp = await handleRequest(
    new Request("https://verify.example.com/api/ping", {
      headers: { Authorization: `Bearer ${env.OAUTH_SECRET}` },
    }),
    env
  );
  assert.equal(okResp.status, 200);
  const data = await okResp.json();
  assert.equal(data.ok, true);
  assert.equal(data.kv_bound, true);
  assert.equal(data.github_oauth_configured, true);
});

test("req_star=false passes immediately even when user has not starred", async () => {
  const env = makeEnv();
  const now = 1_700_000_000;
  const token = await signToken(
    {
      sid: "sid-nostar",
      qq: "555",
      gid: "666",
      repo: "AstrBotDevs/AstrBot",
      expected: "david",
      req_star: false,
      exp: now + 600,
    },
    env.OAUTH_SECRET
  );

  // Landing page reflects optional Star.
  const landing = await handleRequest(
    new Request(`https://verify.example.com/auth?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  assert.equal(landing.status, 200);
  assert.match(await landing.text(), /不强制要求/);

  const startResp = await handleRequest(
    new Request(`https://verify.example.com/auth/start?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  const state = new URL(startResp.headers.get("Location")).searchParams.get("state");
  const csrfCookie = extractCookies(startResp);

  const mockFetch = async (url) => {
    if (url === "https://github.com/login/oauth/access_token") {
      return new Response(JSON.stringify({ access_token: "gho_david" }), { status: 200 });
    }
    if (url === "https://api.github.com/user") {
      return new Response(JSON.stringify({ login: "david", id: 88 }), { status: 200 });
    }
    if (url === "https://api.github.com/user/starred/AstrBotDevs/AstrBot") {
      return new Response(null, { status: 404 });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  const cbResp = await handleRequest(
    new Request(`https://verify.example.com/callback?code=abc&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: csrfCookie },
    }),
    env,
    { fetch: mockFetch, now: () => now }
  );
  assert.equal(cbResp.status, 200);
  const html = await cbResp.text();
  assert.match(html, /验证成功/);
  assert.match(html, /可选/);

  const stored = JSON.parse(await env.VERIFY_KV.get("verified:sid-nostar"));
  assert.equal(stored.github_login, "david");
  assert.equal(stored.starred, false);
});

test("identity-only mode (req_star=false, repo='') hides repo/star UI and skips star API", async () => {
  const env = makeEnv();
  const now = 1_700_000_000;
  const token = await signToken(
    {
      sid: "sid-identity-only",
      qq: "777",
      gid: "888",
      repo: "",
      expected: "eva",
      req_star: false,
      exp: now + 600,
    },
    env.OAUTH_SECRET
  );

  // Landing page must NOT mention repo or Star.
  const landing = await handleRequest(
    new Request(`https://verify.example.com/auth?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  assert.equal(landing.status, 200);
  const landingHtml = await landing.text();
  assert.doesNotMatch(landingHtml, /目标仓库/);
  assert.doesNotMatch(landingHtml, /Star/);

  const startResp = await handleRequest(
    new Request(`https://verify.example.com/auth/start?token=${encodeURIComponent(token)}`),
    env,
    { now: () => now }
  );
  const state = new URL(startResp.headers.get("Location")).searchParams.get("state");
  const csrfCookie = extractCookies(startResp);

  const mockFetch = async (url) => {
    if (url === "https://github.com/login/oauth/access_token") {
      return new Response(JSON.stringify({ access_token: "gho_eva" }), { status: 200 });
    }
    if (url === "https://api.github.com/user") {
      return new Response(JSON.stringify({ login: "eva", id: 101 }), { status: 200 });
    }
    throw new Error(`Star API must not be called in identity-only mode: ${url}`);
  };

  const cbResp = await handleRequest(
    new Request(`https://verify.example.com/callback?code=abc&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: csrfCookie },
    }),
    env,
    { fetch: mockFetch, now: () => now }
  );
  assert.equal(cbResp.status, 200);
  const html = await cbResp.text();
  assert.match(html, /验证成功/);
  assert.doesNotMatch(html, /目标仓库/);
  assert.doesNotMatch(html, /查看仓库/);

  const stored = JSON.parse(await env.VERIFY_KV.get("verified:sid-identity-only"));
  assert.equal(stored.github_login, "eva");
  assert.equal(stored.repo, "");
});

test("compact binary v2 stateless /a/<token> link works end-to-end with zero session KV write", async () => {
  const env = makeEnv();
  const now = 1_700_000_000;

  // Build a v2 compact binary token using Web Crypto (matching Python create_compact_oauth_token).
  const nonce = new Uint8Array([1, 2, 3, 4, 5, 6]);
  const expectedBytes = new TextEncoder().encode("frank");
  const repoBytes = new TextEncoder().encode("AstrBotDevs/AstrBot");
  const body = new Uint8Array(26 + expectedBytes.length + repoBytes.length);
  const view = new DataView(body.buffer);
  body[0] = 2; // version
  body[1] = 1; // req_star=true
  view.setUint32(2, now + 3600, false);
  body.set(nonce, 6);
  // qq = 12345 (uint48)
  let qqVal = 12345n;
  for (let i = 5; i >= 0; i--) {
    body[12 + i] = Number(qqVal & 0xffn);
    qqVal >>= 8n;
  }
  // gid = 67890 (uint48)
  let gidVal = 67890n;
  for (let i = 5; i >= 0; i--) {
    body[18 + i] = Number(gidVal & 0xffn);
    gidVal >>= 8n;
  }
  body[24] = expectedBytes.length;
  body.set(expectedBytes, 25);
  body[25 + expectedBytes.length] = repoBytes.length;
  body.set(repoBytes, 26 + expectedBytes.length);

  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(env.OAUTH_SECRET),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const fullMac = new Uint8Array(await crypto.subtle.sign("HMAC", key, body));
  const combined = new Uint8Array(body.length + 16);
  combined.set(body, 0);
  combined.set(fullMac.subarray(0, 16), body.length);
  const compactToken = Buffer.from(combined).toString("base64url");
  assert.ok(compactToken.length < 100);

  // 1. Open /a/<compactToken>
  const landing = await handleRequest(
    new Request(`https://verify.example.com/a/${compactToken}`),
    env,
    { now: () => now }
  );
  assert.equal(landing.status, 200);
  assert.match(await landing.text(), /frank/);
  assert.equal(env.VERIFY_KV.store.size, 0); // Zero KV writes on landing!

  // 2. Start OAuth -> callback -> KV written once on success
  const startResp = await handleRequest(
    new Request(`https://verify.example.com/auth/start?token=${encodeURIComponent(compactToken)}`),
    env,
    { now: () => now }
  );
  assert.equal(startResp.status, 302);
  const state = new URL(startResp.headers.get("Location")).searchParams.get("state");
  const csrfCookie = extractCookies(startResp);

  const mockFetch = async (url) => {
    if (url === "https://github.com/login/oauth/access_token") {
      return new Response(JSON.stringify({ access_token: "gho_frank" }), { status: 200 });
    }
    if (url === "https://api.github.com/user") {
      return new Response(JSON.stringify({ login: "frank", id: 202 }), { status: 200 });
    }
    if (url === "https://api.github.com/user/starred/AstrBotDevs/AstrBot") {
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  const cbResp = await handleRequest(
    new Request(`https://verify.example.com/callback?code=xyz&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: csrfCookie },
    }),
    env,
    { fetch: mockFetch, now: () => now }
  );
  assert.equal(cbResp.status, 200);
  assert.match(await cbResp.text(), /验证成功/);
  assert.equal(env.VERIFY_KV.store.size, 1);
});
