import { workerIdentity } from "../../services/workerIdentity";
import type { NextApiRequest, NextApiResponse } from "next";
import { requestId } from "../../services/requestId";
import { portalProxyHeaders } from "../../services/portalProxySession";
import axios from "axios";
import { Transform, type Readable } from "stream";
import { pipeline } from "stream/promises";

const getTarget = () => {
  const target = process.env.API_PROXY_TARGET?.trim();
  if (!target) {
    throw new Error("api_proxy_target_missing");
  }
  return target;
};
const PROXY_MAX_BODY_BYTES = Number(process.env.API_PROXY_MAX_BODY_BYTES || 25 * 1024 * 1024);
const PROXY_MAX_RESPONSE_BYTES = Number(process.env.API_PROXY_MAX_RESPONSE_BYTES || 100 * 1024 * 1024);

export const config = {
  api: {
    bodyParser: false,
    responseLimit: false,
    externalResolver: true,
  },
};

const hopByHopHeaders = new Set([
  "x-serverless-authorization",
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

const copyRequestHeaders = (req: NextApiRequest) => {
  const headers: Record<string, string> = {};
  for (const [key, value] of Object.entries(req.headers)) {
    const normalizedKey = key.toLowerCase();
    if (!value || normalizedKey === "host" || hopByHopHeaders.has(normalizedKey)) continue;
    headers[key] = Array.isArray(value) ? value.join(",") : value;
  }
  return headers;
};

const copyResponseHeaders = (res: NextApiResponse, headers: Record<string, unknown>) => {
  for (const [key, value] of Object.entries(headers)) {
    const normalizedKey = key.toLowerCase();
    if (value === undefined || hopByHopHeaders.has(normalizedKey)) continue;
    res.setHeader(key, value as string | string[]);
  }
};

const contentLengthExceeds = (value: string | string[] | undefined, limit: number) => {
  const raw = Array.isArray(value) ? value[0] : value;
  const parsed = Number(raw || 0);
  return Number.isFinite(parsed) && parsed > limit;
};

const limitStream = (limit: number) => {
  let seen = 0;
  return new Transform({
    transform(chunk, _encoding, callback) {
      seen += Buffer.byteLength(chunk);
      if (seen > limit) {
        callback(new Error("stream_size_limit_exceeded"));
        return;
      }
      callback(null, chunk);
    },
  });
};

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  const identifier = requestId(Array.isArray(req.headers["x-request-id"]) ? req.headers["x-request-id"][0] : req.headers["x-request-id"]);
  res.setHeader("X-Request-Id", identifier);
  if (contentLengthExceeds(req.headers["content-length"], PROXY_MAX_BODY_BYTES)) {
    res.status(413).json({ error: "request_too_large" });
    return;
  }
  const controller = new AbortController();
  let upstream: Readable | undefined;
  const abort = () => controller.abort();
  const onClose = () => { if (!res.writableFinished) abort(); };
  req.once("aborted", abort);
  res.once("close", onClose);
  try {
    const incoming = new URL(req.url || "", "http://localhost");
    const path = incoming.pathname.replace(/^\/api\/(?:hospital(?:\/|$))?/, "");
    const worker = getTarget();
    const target = path === "portal" || path.startsWith("portal/") ? process.env.PORTAL_AUTH_PROXY_TARGET || worker : worker;
    const url = target + "/" + path + incoming.search;

    let forwarded: Headers;
    try {
      forwarded = portalProxyHeaders(`/api/${path}`, req.method || "GET", new Headers(copyRequestHeaders(req)), Object.fromEntries(Object.entries(req.cookies).filter((entry): entry is [string, string] => typeof entry[1] === "string")), process.env.PORTAL_PUBLIC_ORIGIN || "");
    } catch {
      res.status(403).json({ error: "portal_session_request_rejected" });
      return;
    }
    if (process.env.SAWA_WORKER_IAM === "1" && target === worker) {
      try {
        for (const [key, value] of Object.entries(await workerIdentity(worker))) forwarded.set(key, value);
      } catch {
        res.status(503).json({ error: "worker_identity_unavailable" });
        return;
      }
    }
    const headers = Object.fromEntries(forwarded.entries());
    // Axios advertises compression by default, but this proxy forwards raw bytes.
    headers["accept-encoding"] ||= "identity";
    headers["x-request-id"] = identifier;
    const data = req.method && ["GET", "HEAD"].includes(req.method) ? undefined : req.pipe(limitStream(PROXY_MAX_BODY_BYTES));

    const response = await axios.request({
      url,
      method: req.method,
      headers,
      data,
      responseType: "stream",
      validateStatus: () => true,
      decompress: false,
      maxBodyLength: PROXY_MAX_BODY_BYTES,
      maxContentLength: PROXY_MAX_RESPONSE_BYTES,
      maxRedirects: 0,
      signal: controller.signal,
    });
    upstream = response.data;

    if (contentLengthExceeds(response.headers["content-length"] as string | string[] | undefined, PROXY_MAX_RESPONSE_BYTES)) {
      upstream?.destroy();
      res.status(502).json({ error: "upstream_response_too_large" });
      return;
    }
    res.status(response.status);
    copyResponseHeaders(res, response.headers);
    res.setHeader("X-Request-Id", identifier);
    if (req.method === "HEAD") {
      upstream?.destroy();
      res.end();
      return;
    }
    await pipeline(response.data, limitStream(PROXY_MAX_RESPONSE_BYTES), res);
  } catch (err) {
    if (controller.signal.aborted || res.destroyed) return;
    if (res.headersSent) {
      res.destroy(err instanceof Error ? err : new Error("proxy_stream_failed"));
      return;
    }
    res.status(502).json({ error: "proxy_failed" });
  } finally {
    req.removeListener("aborted", abort);
    res.removeListener("close", onClose);
    if (upstream && !upstream.readableEnded) upstream.destroy();
  }
}
