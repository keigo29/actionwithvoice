import { test } from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import { check, STALE_MIN } from "../src/watch.js";

class KV {
  constructor() { this.m = new Map(); }
  async get(k) { return this.m.has(k) ? this.m.get(k) : null; }
  async put(k, v) { this.m.set(k, v); }
  async delete(k) { this.m.delete(k); }
}

const MIN = 60000;

function env(extra = {}) {
  return { ACCESS_KEY: "himitsu", RAY_KV: new KV(), NTFY_TOPIC: "ray-test", ...extra };
}

function post(path, body, key = "himitsu") {
  return new Request(`https://x.dev${path}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

test("Ray の生存の知らせを残す（合言葉が要る）", async () => {
  const e = env();
  assert.equal((await worker.fetch(post("/ray/alive", { who: "server" }, "wrong"), e)).status, 401);
  assert.equal((await worker.fetch(post("/ray/alive", { who: "nanika" }), e)).status, 400);
  assert.equal((await worker.fetch(post("/ray/alive", { who: "server" }), e)).status, 200);
  const res = await worker.fetch(new Request("https://x.dev/ray/status", { headers: { Authorization: "Bearer himitsu" } }), e);
  const st = await res.json();
  assert.equal(st.server.down, false);
  assert.equal(st.desk, undefined); // 一度も来ていない Ray は見ない
});

test("KV が無ければ 503（まだ設定していない）", async () => {
  const res = await worker.fetch(post("/ray/alive", { who: "desk" }), env({ RAY_KV: undefined }));
  assert.equal(res.status, 503);
});

test("止まったら1回だけ知らせ、戻ったら知らせる", async () => {
  const e = env();
  const sent = [];
  const fetcher = async (url, init) => { sent.push([url, init.body]); return new Response("ok"); };
  const t0 = 1_000_000_000_000;
  await e.RAY_KV.put("alive:server", String(t0));
  assert.deepEqual(await check(e, t0 + 5 * MIN, fetcher), []);
  assert.deepEqual(await check(e, t0 + (STALE_MIN + 1) * MIN, fetcher), ["server:down"]);
  assert.deepEqual(await check(e, t0 + (STALE_MIN + 11) * MIN, fetcher), []); // 同じことは1回だけ
  assert.match(sent[0][0], /ntfy\.sh\/ray-test$/);
  assert.match(sent[0][1], /iPhone 用の Rayが止まっています/);
  await e.RAY_KV.put("alive:server", String(t0 + 40 * MIN));
  assert.deepEqual(await check(e, t0 + 41 * MIN, fetcher), ["server:up"]);
});

test("知らせ先が無ければ、何も送らない", async () => {
  const e = env({ NTFY_TOPIC: "" });
  await e.RAY_KV.put("alive:desk", "1");
  assert.deepEqual(await check(e, 100 * MIN, async () => { throw new Error("送った"); }), []);
});
