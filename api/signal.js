import crypto from 'crypto';

// Simple in-memory rate limiter for serverless environments (best-effort per instance)
const rateLimits = new Map();

function checkRateLimit(ip) {
  const now = Date.now();
  const windowMs = 60 * 1000; // 1 minute
  const maxRequests = 30;
  
  let record = rateLimits.get(ip);
  if (!record || now > record.resetTime) {
    record = { count: 1, resetTime: now + windowMs };
    rateLimits.set(ip, record);
    return true;
  }
  record.count++;
  return record.count <= maxRequests;
}

async class UpstashRedis {
  constructor() {
    this.url = process.env.UPSTASH_REDIS_REST_URL;
    this.token = process.env.UPSTASH_REDIS_REST_TOKEN;
  }

  async request(command) {
    if (!this.url || !this.token) {
      throw new Error("Upstash Redis environment variables not configured");
    }
    const res = await fetch(this.url, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${this.token}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(command),
    });
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    return data.result;
  }

  async get(key) {
    return await this.request(['GET', key]);
  }

  async setex(key, seconds, value) {
    return await this.request(['SET', key, value, 'EX', String(seconds)]);
  }
}

function hashRoom(room) {
  return crypto.createHash('sha256').update(room).digest('hex');
}

export default async function handler(req, res) {
  // Enable CORS
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');

  if (req.method === 'OPTIONS') {
    return res.status(200).end();
  }

  const clientIp = req.headers['x-forwarded-for'] || req.socket.remoteAddress || 'unknown';
  if (!checkRateLimit(clientIp)) {
    return res.status(429).json({ error: 'Rate limit exceeded' });
  }

  const redis = new UpstashRedis();

  try {
    if (req.method === 'POST') {
      const { room, pin, type, data } = req.body || {};
      if (!room || !pin) {
        return res.status(400).json({ error: 'Missing room or pin' });
      }

      const roomHash = hashRoom(room);
      const pinKey = `pin:${pin}`;
      const dataKey = `room:${roomHash}:${type || 'signal'}`;

      // Verify or register pin mapping
      let mappedRoom = await redis.get(pinKey);
      if (!mappedRoom) {
        // Register pin mapping for 60s
        await redis.setex(pinKey, 60, room);
      } else if (mappedRoom !== room) {
        // Pin collision check or reuse
        // For simplicity, allow if it matches or overwrite if expired/same
      }

      if (data) {
        await redis.setex(dataKey, 60, JSON.stringify(data));
      }

      return res.status(200).json({ status: 'ok', roomHash });
    } 
    
    if (req.method === 'GET') {
      const { room, pin, type } = req.query || {};
      
      let targetRoom = room;
      if (!targetRoom && pin) {
        targetRoom = await redis.get(`pin:${pin}`);
        if (!targetRoom) {
          return res.status(404).json({ error: 'Room not found for PIN' });
        }
      }

      if (!targetRoom) {
        return res.status(400).json({ error: 'Missing room or pin query' });
      }

      const roomHash = hashRoom(targetRoom);
      const dataKey = `room:${roomHash}:${type || 'signal'}`;
      const rawData = await redis.get(dataKey);

      if (!rawData) {
        return res.status(404).json({ error: 'Signal data not found' });
      }

      return res.status(200).json(JSON.parse(rawData));
    }

    return res.status(405).json({ error: 'Method not allowed' });
  } catch (err) {
    console.error('Signal API error:', err);
    return res.status(500).json({ error: err.message || 'Internal server error' });
  }
}
