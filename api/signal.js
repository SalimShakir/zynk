const crypto = require('crypto');

// ---------------------------------------------------------------------------
// Vercel + Upstash Redis signaling for Zynk WebRTC SDP exchange.
//
// Protocol:
//   POST   /api/signal  { room?, pin?, type: 'offer'|'answer'|'candidate', data? }
//   GET    /api/signal  ?room=<room>&type=<offer|answer|candidate>   (consumes the value)
//   GET    /api/signal  ?pin=<6-digit>&type=<offer|answer|candidate> (PIN -> room lookup)
//   DELETE /api/signal  ?pin=<6-digit>&room=<room>                   (remove PIN on close)
//
// Two pairing flows share the same endpoint:
//   1) 128-bit room link: PC shows/prints https://<vercel>/#room=<32-hex> (128-bit).
//       Phone opens it, reads room from the URL, offers via POST, polls for answer.
//   2) 6-digit PIN: PC registers pin->room once on startup (POST {pin, room} with
//       no type/data), phone enters the PIN and offers via POST {pin, type:'offer',
//       data}; the API resolves the room from the session-long PIN mapping.
//
// The PIN mapping lives until the PC app closes (24h safety cap, NX collision
// protection). Only SDP offer/answer/candidate values use the 60s one-shot TTL.
// ---------------------------------------------------------------------------

const TTL_SECONDS = 60;
const PIN_TTL_SECONDS = 24 * 60 * 60;
const RATE_WINDOW_MS = 60 * 1000;
const RATE_MAX = 600; // requests/min/IP (best-effort); PC + phone poll signaling ~3-5 req/s

// Best-effort in-memory rate limiter (serverless: one counter per function instance).
const rateLimits = new Map();

function checkRateLimit(ip) {
  const now = Date.now();
  const record = rateLimits.get(ip);
  if (!record || now > record.resetAt) {
    rateLimits.set(ip, { count: 1, resetAt: now + RATE_WINDOW_MS });
    return true;
  }
  if (record.count >= RATE_MAX) return false;
  record.count += 1;
  return true;
}

function roomKey(room) {
  return 'signal:' + crypto.createHash('sha256').update(String(room)).digest('hex');
}

function pinKey(pin) {
  return 'pin:' + String(pin);
}

function isValidType(type) {
  return type === 'offer' || type === 'answer' || type === 'candidate';
}

async function redisFetch(redis, command) {
  const res = await fetch(redis.url, {
    method: 'POST',
    headers: {
      Authorization: 'Bearer ' + redis.token,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(command),
  });
  const text = await res.text();
  let data = null;
  try {
    data = JSON.parse(text);
  } catch (e) {
    data = null;
  }
  if (!data) throw new Error('Upstash returned non-JSON (HTTP ' + res.status + ')');
  if (data.error) throw new Error('Upstash: ' + data.error);
  if (!res.ok) throw new Error('Upstash HTTP ' + res.status);
  return data.result;
}

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj || {});
  res.setHeader('Content-Type', 'application/json');
  res.setHeader('Content-Length', String(Buffer.byteLength(body)));
  res.writeHead(status);
  res.end(body);
  return;
}

async function handle(req, res) {
  // CORS (harmless when PWA and API share an origin; required otherwise).
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');

  if (req.method === 'OPTIONS') {
    res.writeHead(204);
    res.end();
    return;
  }

  const clientIp =
    (typeof req.headers['x-forwarded-for'] === 'string'
      ? req.headers['x-forwarded-for'].split(',')[0]
      : '') ||
    (req.socket && req.socket.remoteAddress) ||
    'unknown';
  if (!checkRateLimit(String(clientIp).trim() || 'unknown')) {
    sendJson(res, 429, { error: 'Rate limit exceeded' });
    return;
  }

  const redis = {
    url: process.env.UPSTASH_REDIS_REST_URL || process.env.KV_REST_API_URL,
    token: process.env.UPSTASH_REDIS_REST_TOKEN || process.env.KV_REST_API_TOKEN,
  };
  const configured = !!(redis.url && redis.token);

  if (!configured) {
    sendJson(res, 503, {
      error: 'Signaling backend not configured',
      code: 'UPSTASH_MISSING',
      hint: 'Set UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN (or KV_REST_API_URL and KV_REST_API_TOKEN), then redeploy.',
    });
    return;
  }

  async function redisCall(command) {
    if (!configured) throw new Error('Upstash Redis environment variables not configured');
    return await redisFetch(redis, command);
  }

  // ---- Read the request body safely ----
  // Vercel's Node runtime pre-parses JSON bodies into an object, while local
  // runs may leave req.body undefined (raw stream) or as a Buffer/string.
  let body;
  try {
    if (req.body !== null && typeof req.body === 'object' && !Buffer.isBuffer(req.body)) {
      body = req.body;
    } else {
      const raw = req.body === undefined || req.body === null
        ? (typeof req.on === 'function'
            ? await new Promise((resolve, reject) => {
                const chunks = [];
                req.on('data', (c) => chunks.push(c));
                req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
                req.on('error', reject);
              })
            : '')
        : (Buffer.isBuffer(req.body) ? req.body.toString('utf8') : String(req.body));
      body = raw ? JSON.parse(raw) : {};
    }
  } catch (e) {
    sendJson(res, 400, { error: 'Invalid JSON body' });
    return;
  }
  body = body || {};

  const url = new URL(req.url, 'http://localhost');
  const params = url.searchParams;

  if (req.method === 'POST') {
    const { room, pin, type, data, from } = body;

    // Pin registration: PC advertises a 6-digit PIN mapped to its room for the
    // whole session. NX prevents two PCs from claiming the same PIN; the 24h EX
    // is only a safety cap (the PC sends DELETE when it closes).
    if (pin && String(pin).match(/^\d{6}$/) && !type && data === undefined) {
      if (!room) {
        sendJson(res, 400, { error: 'Missing room' });
        return;
      }
      const result = await redisCall([
        'SET', pinKey(pin), String(room), 'NX', 'EX', String(PIN_TTL_SECONDS),
      ]);
      if (result === null) {
        const existing = await redisCall(['GET', pinKey(pin)]);
        if (String(existing || '') !== String(room)) {
          sendJson(res, 409, { error: 'PIN already in use', code: 'PIN_COLLISION' });
          return;
        }
      }
      sendJson(res, 200, { status: 'registered', room: String(room), roomHash: roomKey(room) });
      return;
    }

    // Offer / answer / candidate submission.
    if (!isValidType(type) || data === undefined) {
      sendJson(res, 400, { error: 'Missing type or data' });
      return;
    }

    let targetRoom = room || null;
    if (pin) {
      if (!String(pin).match(/^\d{6}$/)) {
        sendJson(res, 400, { error: 'PIN must be 6 digits' });
        return;
      }
      const mapped = await redisCall(['GET', pinKey(pin)]);
      if (!mapped) {
        sendJson(res, 400, { error: 'PIN not found or expired' });
        return;
      }
      targetRoom = mapped;
    }
    if (!targetRoom) {
      sendJson(res, 400, { error: 'Missing room or PIN' });
      return;
    }

    const baseKey = roomKey(targetRoom);
    if (type === 'candidate') {
      const suffix = (from === 'phone' || from === 'pc') ? ('candidate:' + from) : 'candidate';
      const key = baseKey + ':' + suffix;
      const payload = JSON.stringify({ type, from: from || null, data, at: Date.now(), ttl: TTL_SECONDS });
      await redisCall(['RPUSH', key, payload]);
      await redisCall(['EXPIRE', key, String(TTL_SECONDS)]);
    } else {
      if (type === 'offer') {
        // Clear any stale answer/candidates from an earlier handshake in this room.
        await redisCall(['DEL', baseKey + ':answer', baseKey + ':candidate:phone', baseKey + ':candidate:pc', baseKey + ':candidate']);
      }
      const key = baseKey + ':' + type;
      await redisCall(['SET', key, JSON.stringify({ type, data, at: Date.now(), ttl: TTL_SECONDS }), 'EX', String(TTL_SECONDS)]);
    }
    sendJson(res, 200, { status: 'ok', room: targetRoom, roomHash: baseKey });
    return;
  }

  if (req.method === 'DELETE') {
    const pin = params.get('pin');
    const room = params.get('room');
    if (!pin || !String(pin).match(/^\d{6}$/)) {
      sendJson(res, 400, { error: 'PIN must be 6 digits' });
      return;
    }
    const mapped = await redisCall(['GET', pinKey(pin)]);
    if (mapped && room && String(mapped) !== String(room)) {
      sendJson(res, 409, { error: 'PIN belongs to another room' });
      return;
    }
    await redisCall(['DEL', pinKey(pin)]);
    sendJson(res, 200, { status: 'deleted' });
    return;
  }

  if (req.method === 'GET') {
    let targetRoom = params.get('room') || null;
    const type = params.get('type');
    const pin = params.get('pin');
    const from = params.get('from');

    if (!targetRoom && pin) {
      if (!pin.match(/^\d{6}$/)) {
        sendJson(res, 400, { error: 'PIN must be 6 digits' });
        return;
      }
      const mapped = await redisCall(['GET', pinKey(pin)]);
      if (!mapped) {
        sendJson(res, 404, { error: 'Room not found for PIN' });
        return;
      }
      targetRoom = mapped;
    }

    if (!targetRoom || !isValidType(type)) {
      sendJson(res, 400, { error: 'Missing room/pin or invalid type' });
      return;
    }

    const baseKey = roomKey(targetRoom);
    let raw;
    if (type === 'candidate') {
      const suffix = (from === 'phone' || from === 'pc') ? ('candidate:' + from) : 'candidate';
      raw = await redisCall(['LPOP', baseKey + ':' + suffix]);
    } else {
      const key = baseKey + ':' + type;
      raw = await redisCall(['GET', key]);
      if (raw) {
        // One-shot consume: an offer/answer is delivered exactly once.
        await redisCall(['DEL', key]);
      }
    }
    if (!raw) {
      sendJson(res, 404, { error: 'Signal data not found (signaling data lives 60s)' });
      return;
    }

    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (e) {
      parsed = { data: raw };
    }
    sendJson(res, 200, parsed);
    return;
  }

  sendJson(res, 405, { error: 'Method not allowed' });
}

module.exports = async function handler(req, res) {
  try {
    await handle(req, res);
  } catch (err) {
    const detail = err && err.message ? String(err.message).slice(0, 300) : String(err);
    console.error('signal handler error:', detail);
    if (!res.headersSent) {
      sendJson(res, 502, { error: 'Signaling backend unavailable', code: 'UPSTASH_ERROR', detail });
    } else {
      try { res.end(); } catch (e) { /* ignore */ }
    }
  }
};
