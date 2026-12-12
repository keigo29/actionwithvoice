// Ray の見守り（2026-12-12）
// Ray（机の Mac・iPhone 用のサーバー）は、Tailscale の中にしか開いていないので、こちらからは見に行けない。
// そこで Ray が数分ごとに POST /ray/alive で「生きている」と知らせ、ここ（Cloudflare）が KV に時刻を残す。
// 決まった時刻（cron）に見て、しばらく知らせが無ければ、ntfy でスマホに知らせる。戻ったら、戻ったと知らせる。
// KV（RAY_KV）か知らせ先（NTFY_TOPIC）が無ければ、何もしない（設定は README）。

export const STALE_MIN = 20; // これより長く知らせが無ければ「止まっている」
const NAMES = { desk: "机の Ray", server: "iPhone 用の Ray" };

export function isWho(who) {
  return Object.hasOwn(NAMES, who);
}

/** POST /ray/alive {"who": "desk" | "server"} */
export async function markAlive(env, who, now = Date.now()) {
  if (!env.RAY_KV) return false;
  await env.RAY_KV.put(`alive:${who}`, String(now));
  return true;
}

/** 今のようす：{who: {last, minutes, down}} */
export async function status(env, now = Date.now()) {
  const out = {};
  if (!env.RAY_KV) return out;
  for (const who of Object.keys(NAMES)) {
    const last = Number(await env.RAY_KV.get(`alive:${who}`)) || 0;
    if (!last) continue; // 一度も知らせが来ていない Ray は見ない（使っていない）
    const minutes = Math.floor((now - last) / 60000);
    out[who] = { last: new Date(last).toISOString(), minutes, down: minutes >= STALE_MIN };
  }
  return out;
}

async function notify(env, title, message, fetcher = fetch) {
  if (!env.NTFY_TOPIC) return false;
  const res = await fetcher(`https://ntfy.sh/${encodeURIComponent(env.NTFY_TOPIC)}`, {
    method: "POST",
    // 中身には、持ち主のデータを入れない（止まった・戻ったことだけ）。題は ASCII でないと送れないので、本文に書く
    headers: { Tags: "warning" },
    body: `${title}\n${message}`,
  });
  return res.ok;
}

/** cron：止まった Ray があれば知らせる（同じことは1回だけ）。戻ったら戻ったと知らせる */
export async function check(env, now = Date.now(), fetcher = fetch) {
  const sent = [];
  if (!env.RAY_KV) return sent;
  const st = await status(env, now);
  for (const [who, s] of Object.entries(st)) {
    const key = `told:${who}`;
    const told = (await env.RAY_KV.get(key)) === "down";
    if (s.down && !told) {
      const ok = await notify(env, `${NAMES[who]}が止まっています`,
        `${s.minutes}分、知らせがありません。Mac が寝ている・Ray が落ちた・ネットが切れた、のどれかです。`, fetcher);
      if (ok) {
        await env.RAY_KV.put(key, "down");
        sent.push(`${who}:down`);
      }
    } else if (!s.down && told) {
      const ok = await notify(env, `${NAMES[who]}が戻りました`, "また使えます。", fetcher);
      if (ok) {
        await env.RAY_KV.delete(key);
        sent.push(`${who}:up`);
      }
    }
  }
  return sent;
}
