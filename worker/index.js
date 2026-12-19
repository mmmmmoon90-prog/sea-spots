// 바다낚시·차박 지도 — 지역 대항 랭킹 서버
// POST /checkin {sido, spot, kind:"visit"|"catch", fish?}  → 점수 반영
// GET  /rank                                         → 오늘·누적 랭킹
// POST /photo {sido, spot, fish, img(base64 jpeg), consent} → 사진 확인(Claude) 후 잡았어요 +3, 사진 +2
// GET  /photos?spot=키 | /photos?recent=1             → 공개된 인증 사진 목록
// GET  /p/<id>.jpg                                    → 사진
// POST /report {id, reason}                           → 신고(얼굴은 바로, 나머지는 2번 쌓이면 숨김)
// GET  /reports                                       → 숨긴 사진 목록(주간 점검용, 사진 없음)
import { DurableObject } from "cloudflare:workers";

const SEA = {
  강원: "동해", 경북: "동해", 울산: "동해",
  부산: "남해", 경남: "남해", 전남: "남해",
  인천: "서해", 경기: "서해", 충남: "서해", 전북: "서해",
  제주: "제주", 충북: "민물",
};
const POINT = { visit: 1, catch: 3, photo: 2 };
const PHOTO_DAILY = 3; // 한 사람이 하루에 올릴 수 있는 사진 수
const MAX_IMG = 450 * 1024; // 사진 크기 상한(바이트)
const REASONS = { face: "내 얼굴이 나왔어요", bad: "부적절한 사진", off: "낚시와 상관없는 사진", small: "너무 작은 물고기(금지체장)" };
const DAILY_MAX = 10; // 한 사람이 하루에 남길 수 있는 횟수
const ORIGINS = ["https://mmmmmoon90-prog.github.io", "https://recheegoo.s.gy"];

function kstDay(d = new Date()) {
  return new Date(d.getTime() + 9 * 3600e3).toISOString().slice(0, 10);
}

function cors(req) {
  const o = req.headers.get("Origin") || "";
  return {
    "Access-Control-Allow-Origin": ORIGINS.includes(o) ? o : ORIGINS[0],
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Vary": "Origin",
  };
}

function json(req, body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...cors(req) },
  });
}

async function hashWho(req, salt) {
  const ip = req.headers.get("CF-Connecting-IP") || "";
  const ua = req.headers.get("User-Agent") || "";
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(salt + "|" + ip + "|" + ua));
  return [...new Uint8Array(buf)].slice(0, 12).map((b) => b.toString(16).padStart(2, "0")).join("");
}

export class Board extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS pts (day TEXT, sido TEXT, kind TEXT, n INTEGER, PRIMARY KEY (day, sido, kind));
      CREATE TABLE IF NOT EXISTS catches (day TEXT, sido TEXT, fish TEXT, n INTEGER, PRIMARY KEY (day, sido, fish));
      CREATE TABLE IF NOT EXISTS seen (day TEXT, who TEXT, spot TEXT, kind TEXT, PRIMARY KEY (day, who, spot, kind));
      CREATE TABLE IF NOT EXISTS photos (id TEXT PRIMARY KEY, day TEXT, ts INTEGER, sido TEXT, spot TEXT, fish TEXT, img BLOB, hidden INTEGER DEFAULT 0, hid_reason TEXT DEFAULT '');
      CREATE INDEX IF NOT EXISTS photos_spot ON photos (spot, ts);
      CREATE INDEX IF NOT EXISTS photos_ts ON photos (ts);
      CREATE TABLE IF NOT EXISTS reports (id TEXT, who TEXT, reason TEXT, ts INTEGER, PRIMARY KEY (id, who));
      CREATE TABLE IF NOT EXISTS photo_who (day TEXT, who TEXT, n INTEGER, PRIMARY KEY (day, who));
    `);
  }

  checkin(day, who, sido, spot, kind, fish) {
    const used = this.sql.exec("SELECT COUNT(*) AS c FROM seen WHERE day=? AND who=?", day, who).one().c;
    if (used >= DAILY_MAX) return { ok: false, reason: "limit" };
    const dup = this.sql.exec("SELECT 1 FROM seen WHERE day=? AND who=? AND spot=? AND kind=?", day, who, spot, kind).toArray();
    if (dup.length) return { ok: false, reason: "dup" };
    this.sql.exec("INSERT INTO seen VALUES (?,?,?,?)", day, who, spot, kind);
    this.sql.exec(
      "INSERT INTO pts VALUES (?,?,?,1) ON CONFLICT(day, sido, kind) DO UPDATE SET n = n + 1",
      day, sido, kind,
    );
    if (kind === "catch" && fish) {
      this.sql.exec(
        "INSERT INTO catches VALUES (?,?,?,1) ON CONFLICT(day, sido, fish) DO UPDATE SET n = n + 1",
        day, sido, fish,
      );
    }
    // 오래된 중복 방지 기록은 지운다
    this.sql.exec("DELETE FROM seen WHERE day < ?", kstDay(new Date(Date.now() - 2 * 864e5)));
    return { ok: true, left: DAILY_MAX - used - 1 };
  }

  // 사진을 확인하기 전에, 점수를 남길 수 있는 상태인지 먼저 본다(쓸데없는 확인 비용 막기)
  canPhoto(day, who, spot) {
    const used = this.sql.exec("SELECT COUNT(*) AS c FROM seen WHERE day=? AND who=?", day, who).one().c;
    if (used >= DAILY_MAX) return { ok: false, reason: "limit" };
    if (this.sql.exec("SELECT 1 FROM seen WHERE day=? AND who=? AND spot=? AND kind='catch'", day, who, spot).toArray().length) return { ok: false, reason: "dup" };
    const p = this.sql.exec("SELECT n FROM photo_who WHERE day=? AND who=?", day, who).toArray();
    if (p.length && p[0].n >= PHOTO_DAILY) return { ok: false, reason: "plimit" };
    return { ok: true };
  }

  addPhoto(day, who, sido, spot, fish, img) {
    const c = this.canPhoto(day, who, spot);
    if (!c.ok) return c;
    const r = this.checkin(day, who, sido, spot, "catch", fish);
    if (!r.ok) return r;
    this.sql.exec("INSERT OR IGNORE INTO seen VALUES (?,?,?,?)", day, who, spot, "photo");
    this.sql.exec("INSERT INTO pts VALUES (?,?,?,1) ON CONFLICT(day, sido, kind) DO UPDATE SET n = n + 1", day, sido, "photo");
    this.sql.exec("INSERT INTO photo_who VALUES (?,?,1) ON CONFLICT(day, who) DO UPDATE SET n = n + 1", day, who);
    const id = crypto.randomUUID().replace(/-/g, "").slice(0, 16);
    this.sql.exec("INSERT INTO photos (id, day, ts, sido, spot, fish, img) VALUES (?,?,?,?,?,?,?)", id, day, Date.now(), sido, spot, fish, img);
    this.sql.exec("DELETE FROM photo_who WHERE day < ?", kstDay(new Date(Date.now() - 2 * 864e5)));
    return { ok: true, id };
  }

  photos(spot) {
    const q = spot
      ? this.sql.exec("SELECT id, day, sido, spot, fish FROM photos WHERE hidden=0 AND spot=? ORDER BY ts DESC LIMIT 12", spot)
      : this.sql.exec("SELECT id, day, sido, spot, fish FROM photos WHERE hidden=0 ORDER BY ts DESC LIMIT 12");
    const total = this.sql.exec("SELECT COUNT(*) AS c FROM photos WHERE hidden=0").one().c;
    return { photos: q.toArray(), total };
  }

  image(id) {
    const r = this.sql.exec("SELECT img FROM photos WHERE id=? AND hidden=0", id).toArray();
    return r.length ? r[0].img : null;
  }

  report(id, who, reason) {
    const p = this.sql.exec("SELECT hidden FROM photos WHERE id=?", id).toArray();
    if (!p.length) return { ok: false, reason: "none" };
    this.sql.exec("INSERT OR IGNORE INTO reports VALUES (?,?,?,?)", id, who, reason, Date.now());
    const n = this.sql.exec("SELECT COUNT(*) AS c FROM reports WHERE id=?", id).one().c;
    if (!p[0].hidden && (reason === "face" || n >= 2)) this.sql.exec("UPDATE photos SET hidden=1, hid_reason=? WHERE id=?", reason, id);
    return { ok: true, hidden: reason === "face" || n >= 2 };
  }

  hiddenList() {
    const rows = this.sql.exec("SELECT id, day, sido, spot, fish, hid_reason FROM photos WHERE hidden=1 ORDER BY ts DESC LIMIT 50").toArray();
    for (const r of rows) r.reports = this.sql.exec("SELECT reason, COUNT(*) AS n FROM reports WHERE id=? GROUP BY reason", r.id).toArray();
    return { hidden: rows };
  }

  rank(day) {
    const agg = (rows) => {
      const by = {};
      for (const r of rows) {
        const b = (by[r.sido] ||= { sido: r.sido, sea: SEA[r.sido] || "", visit: 0, catch: 0, photo: 0, score: 0 });
        b[r.kind] += r.n;
        b.score += r.n * (POINT[r.kind] || 0);
      }
      const regions = Object.values(by).sort((a, b) => b.score - a.score);
      const seas = {};
      for (const r of regions) {
        const s = (seas[r.sea] ||= { sea: r.sea, visit: 0, catch: 0, photo: 0, score: 0 });
        s.visit += r.visit; s.catch += r.catch; s.photo += r.photo; s.score += r.score;
      }
      return { regions, seas: Object.values(seas).sort((a, b) => b.score - a.score) };
    };
    const today = agg(this.sql.exec("SELECT sido, kind, n FROM pts WHERE day=?", day).toArray());
    const all = agg(this.sql.exec("SELECT sido, kind, SUM(n) AS n FROM pts GROUP BY sido, kind").toArray());
    today.fish = this.sql.exec(
      "SELECT sido, fish, n FROM catches WHERE day=? ORDER BY n DESC LIMIT 12", day,
    ).toArray();
    return { day, today, all };
  }
}

// 사진 확인: 낚시·물고기 사진인지, 부적절한 사진이 아닌지 (사람 얼굴은 막지 않음 — 사용자 2026-12-19)
async function checkPhoto(env, b64) {
  if (!env.ANTHROPIC_API_KEY) return { ok: false, reason: "check", err: "키 없음" };
  const prompt = `바다낚시 지도의 '오늘 잡았어요' 인증 사진이야. 아래 기준으로 판단해서 JSON 한 줄만 답해.
허용: 잡은 물고기·오징어·문어·조개 같은 수산물, 낚시 장면(낚싯대·채비·바다·갯바위·배 위), 물고기를 든 사람(얼굴이 나와도 허용), 손질 중인 물고기.
거부: 성적인 사진·노출, 잔인하거나 혐오스러운 사진(일반적인 물고기 손질·피는 허용), 낚시·바다와 상관없는 사진(셀카만, 음식점 음식, 풍경 없는 실내, 화면 캡처), 광고·전화번호·QR코드·글자 위주 이미지, 신분증·차량 번호판이 크게 보이는 사진.
형식: {"ok":true} 또는 {"ok":false,"why":"bad|off|spam"} (bad=성적·잔인·혐오, off=낚시와 상관없음, spam=광고·글자·개인정보)`;
  try {
    const r = await fetch("https://api.anthropic.com/v1/messages", {
      method: "POST",
      headers: { "x-api-key": env.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json" },
      body: JSON.stringify({
        model: env.CLAUDE_MODEL || "claude-haiku-5-5", max_tokens: 60,
        messages: [{ role: "user", content: [
          { type: "image", source: { type: "base64", media_type: "image/jpeg", data: b64 } },
          { type: "text", text: prompt },
        ] }],
      }),
    });
    if (!r.ok) {
      let e = "";
      try { const ej = await r.json(); e = (ej.error && (ej.error.type + ": " + ej.error.message)) || ""; } catch {}
      return { ok: false, reason: "check", code: r.status, err: String(e).slice(0, 160) };
    }
    const j = await r.json();
    const t = (j.content || []).map((c) => c.text || "").join("");
    const m = t.match(/\{[^{}]*\}/);
    const v = m ? JSON.parse(m[0]) : null;
    if (!v || typeof v.ok !== "boolean") return { ok: false, reason: "check" };
    return v.ok ? { ok: true } : { ok: false, reason: "reject", why: String(v.why || "off") };
  } catch (e) { return { ok: false, reason: "check", err: "연결 실패" }; }
}

function b64bytes(b64) {
  const bin = atob(b64);
  const u = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
  return u;
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { headers: cors(req) });
    const board = env.BOARD.get(env.BOARD.idFromName("main"));
    const day = kstDay();

    if (url.pathname === "/rank" && req.method === "GET") {
      const r = await board.rank(day);
      const res = json(req, r);
      res.headers.set("Cache-Control", "public, max-age=30");
      return res;
    }

    if (url.pathname === "/checkin" && req.method === "POST") {
      let b;
      try { b = await req.json(); } catch { return json(req, { ok: false, reason: "bad" }, 400); }
      const sido = String(b.sido || "");
      const kind = String(b.kind || "");
      const spot = String(b.spot || "").slice(0, 40);
      const fish = kind === "catch" ? String(b.fish || "기타").replace(/[<>&"'\s]/g, "").slice(0, 12) || "기타" : "";
      if (!SEA[sido] || !POINT[kind] || !spot) return json(req, { ok: false, reason: "bad" }, 400);
      const who = await hashWho(req, day);
      const r = await board.checkin(day, who, sido, spot, kind, fish);
      return json(req, r, r.ok ? 200 : 429);
    }

    if (url.pathname === "/photo" && req.method === "POST") {
      let b;
      try { b = await req.json(); } catch { return json(req, { ok: false, reason: "bad" }, 400); }
      const sido = String(b.sido || "");
      const spot = String(b.spot || "").slice(0, 40);
      const fish = String(b.fish || "").replace(/[<>&"'\s]/g, "").slice(0, 12);
      const b64 = String(b.img || "").replace(/^data:image\/jpeg;base64,/, "");
      if (!SEA[sido] || !spot || !fish || b.consent !== true || !b64) return json(req, { ok: false, reason: "bad" }, 400);
      let img;
      try { img = b64bytes(b64); } catch { return json(req, { ok: false, reason: "bad" }, 400); }
      if (img.length > MAX_IMG || img[0] !== 0xff || img[1] !== 0xd8) return json(req, { ok: false, reason: "bad" }, 400);
      const who = await hashWho(req, day);
      const pre = await board.canPhoto(day, who, spot);
      if (!pre.ok) return json(req, pre, 429);
      const chk = await checkPhoto(env, b64);
      if (!chk.ok) return json(req, chk, 200);
      const r = await board.addPhoto(day, who, sido, spot, fish, img.buffer);
      return json(req, r, r.ok ? 200 : 429);
    }

    if (url.pathname === "/photos" && req.method === "GET") {
      const spot = url.searchParams.get("spot");
      const r = await board.photos(spot ? spot.slice(0, 40) : null);
      const res = json(req, r);
      res.headers.set("Cache-Control", "public, max-age=30");
      return res;
    }

    const pm = url.pathname.match(/^\/p\/([0-9a-f]{16})\.jpg$/);
    if (pm && req.method === "GET") {
      const img = await board.image(pm[1]);
      if (!img) return new Response("없음", { status: 404, headers: cors(req) });
      return new Response(img, { headers: { "Content-Type": "image/jpeg", "Cache-Control": "public, max-age=300", ...cors(req) } });
    }

    if (url.pathname === "/report" && req.method === "POST") {
      let b;
      try { b = await req.json(); } catch { return json(req, { ok: false, reason: "bad" }, 400); }
      const id = String(b.id || ""), reason = String(b.reason || "");
      if (!/^[0-9a-f]{16}$/.test(id) || !REASONS[reason]) return json(req, { ok: false, reason: "bad" }, 400);
      const who = await hashWho(req, "report");
      return json(req, await board.report(id, who, reason));
    }

    if (url.pathname === "/reports" && req.method === "GET") return json(req, await board.hiddenList());

    if (url.pathname === "/") return json(req, { ok: true, name: "sea-spots rank" });
    return json(req, { ok: false }, 404);
  },
};
