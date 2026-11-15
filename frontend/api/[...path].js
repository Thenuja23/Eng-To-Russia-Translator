// Same-origin Vercel -> FastAPI proxy.
//
// Lives in frontend/api because the Vercel project's Root Directory is
// `frontend`: anything outside that folder (including a repo-root api/ or
// vercel.json) is never deployed. This package is "type": "module", so the
// handler must be an ES module.
//
// The backend URL stays server-side and cookies are forwarded so the HttpOnly
// account session keeps working on the same origin.

const REQUEST_HEADERS = ['accept', 'content-type', 'cookie', 'origin', 'user-agent', 'x-requested-with']
// `location` matters: /auth/google/start and the OAuth callback answer with
// redirects that the browser itself must follow.
const RESPONSE_HEADERS = ['content-type', 'cache-control', 'www-authenticate', 'retry-after', 'location']

function sendJson(res, status, body) {
  res.statusCode = status
  res.setHeader('content-type', 'application/json; charset=utf-8')
  res.end(JSON.stringify(body))
}

// Read the raw request stream so binary uploads (multipart images for OCR)
// reach FastAPI byte-for-byte. Only fall back to the runtime-parsed req.body
// when the stream was already consumed.
async function readBody(req) {
  if (req.method === 'GET' || req.method === 'HEAD') return undefined
  const chunks = []
  for await (const chunk of req) chunks.push(Buffer.from(chunk))
  if (chunks.length) return Buffer.concat(chunks)
  const parsed = req.body
  if (parsed === undefined || parsed === null) return undefined
  if (Buffer.isBuffer(parsed) || typeof parsed === 'string') return parsed
  return JSON.stringify(parsed)
}

export default async function proxyApi(req, res) {
  const backend = (process.env.BACKEND_URL || '').trim().replace(/\/+$/, '')
  if (!backend) {
    return sendJson(res, 503, {
      detail: 'API backend is not configured on this deployment. Set BACKEND_URL and redeploy.',
    })
  }

  let backendUrl
  try {
    backendUrl = new URL(backend)
    if (backendUrl.protocol !== 'https:' && !['localhost', '127.0.0.1'].includes(backendUrl.hostname)) {
      throw new Error('BACKEND_URL must use HTTPS outside localhost.')
    }
  } catch (error) {
    return sendJson(res, 500, { detail: error.message || 'BACKEND_URL is invalid.' })
  }

  // Depending on how the rewrite is applied, req.url is either the original
  // path (/auth/me) or the rewritten one (/api/auth/me). Normalise both.
  const incoming = new URL(req.url, 'https://vercel.invalid')
  const backendPath = incoming.pathname.replace(/^\/api(?=\/)/, '')
  const target = `${backendUrl.origin}${backendUrl.pathname.replace(/\/+$/, '')}${backendPath}${incoming.search}`

  const headers = {}
  for (const name of REQUEST_HEADERS) {
    if (req.headers[name]) headers[name] = req.headers[name]
  }
  headers['x-forwarded-host'] = req.headers['x-forwarded-host'] || req.headers.host || ''
  headers['x-forwarded-proto'] = 'https'
  // Keep the real client address so the backend's per-IP rate limits do not
  // collapse every visitor into one Vercel IP.
  if (req.headers['x-forwarded-for']) headers['x-forwarded-for'] = req.headers['x-forwarded-for']

  try {
    const body = await readBody(req)
    // redirect: 'manual' so Google OAuth redirects reach the browser instead of
    // being followed server-side.
    const upstream = await fetch(target, { method: req.method, headers, body, redirect: 'manual' })
    const payload = Buffer.from(await upstream.arrayBuffer())

    const contentType = upstream.headers.get('content-type') || ''
    if (upstream.status >= 400 && !/json/i.test(contentType)) {
      // A host in front of the API (dead tunnel, sleeping service, wrong
      // BACKEND_URL) answered with plain text/HTML. Turn it into the JSON shape
      // the UI already understands instead of an opaque error.
      return sendJson(res, upstream.status >= 500 ? 502 : upstream.status, {
        detail:
          `The API backend answered HTTP ${upstream.status} without a JSON body. ` +
          'Check that BACKEND_URL points at the running FastAPI service.',
      })
    }

    res.statusCode = upstream.status
    for (const name of RESPONSE_HEADERS) {
      const value = upstream.headers.get(name)
      if (value) res.setHeader(name, value)
    }
    const cookies = upstream.headers.getSetCookie?.() || []
    if (cookies.length) res.setHeader('set-cookie', cookies)
    res.end(payload)
  } catch {
    // Do not include request headers/body or upstream credentials in errors.
    sendJson(res, 502, {
      detail: 'Could not reach the API backend. Check BACKEND_URL and backend availability.',
    })
  }
}
