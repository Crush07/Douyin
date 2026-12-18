import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const base = process.env.VITE_BASE || '/'
const videoProxyPath = `${base}__douyin_video`
const PLAY_URL_HOST = 'www.douyin.com'
const CDN_HOST_SUFFIX = '.douyinvod.com'
const MAX_REDIRECTS = 5

function douyinVideoProxy() {
  return {
    name: 'douyin-video-proxy',
    configureServer(server) {
      server.middlewares.use(async (req, res, next) => {
        const requestUrl = new URL(req.url || '/', 'http://localhost')
        if (requestUrl.pathname !== videoProxyPath) return next()
        if (req.method !== 'GET' && req.method !== 'HEAD') {
          res.writeHead(405, { Allow: 'GET, HEAD' }).end('Method not allowed')
          return
        }

        let upstreamUrl
        try {
          upstreamUrl = new URL(requestUrl.searchParams.get('url') || '')
        } catch {
          res.writeHead(400).end('Invalid video URL')
          return
        }
        if (upstreamUrl.protocol !== 'https:' || upstreamUrl.hostname !== PLAY_URL_HOST || upstreamUrl.pathname !== '/aweme/v1/play/') {
          res.writeHead(400).end('Only Douyin play URLs are allowed')
          return
        }

        const range = req.headers.range
        const headers = {
          Accept: 'video/*,*/*;q=0.8',
          'User-Agent': req.headers['user-agent'] || 'Mozilla/5.0',
          Referer: 'https://www.douyin.com/',
        }
        if (range) headers.Range = range

        try {
          let currentUrl = upstreamUrl
          let referer = headers.Referer
          let upstream
          for (let redirects = 0; redirects <= MAX_REDIRECTS; redirects += 1) {
            upstream = await fetch(currentUrl, {
              method: req.method,
              headers: { ...headers, Referer: referer },
              redirect: 'manual',
              signal: AbortSignal.timeout(30000),
            })

            if (![301, 302, 303, 307, 308].includes(upstream.status)) break
            const location = upstream.headers.get('location')
            await upstream.body?.cancel()
            if (!location || redirects === MAX_REDIRECTS) {
              res.writeHead(502).end('Video redirect limit exceeded')
              return
            }
            const nextUrl = new URL(location, currentUrl)
            if (nextUrl.protocol !== 'https:' || !nextUrl.hostname.endsWith(CDN_HOST_SUFFIX)) {
              res.writeHead(502).end('Unexpected video redirect host')
              return
            }
            referer = nextUrl.href
            currentUrl = nextUrl
          }

          const responseHeaders = {
            'Cache-Control': 'no-store',
            'Accept-Ranges': upstream.headers.get('accept-ranges') || 'bytes',
          }
          for (const name of ['content-type', 'content-length', 'content-range', 'etag', 'last-modified']) {
            const value = upstream.headers.get(name)
            if (value) responseHeaders[name] = value
          }
          res.writeHead(upstream.status, responseHeaders)
          if (req.method === 'HEAD' || !upstream.body) {
            res.end()
          } else {
            await pipeline(Readable.fromWeb(upstream.body), res)
          }
        } catch (error) {
          if (!res.headersSent) res.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' })
          if (!res.writableEnded) res.end('Video upstream request failed')
          server.config.logger.error(`[douyin-video-proxy] ${error.message}`)
        }
      })
    },
  }
}

export default defineConfig({
  plugins: [vue(), douyinVideoProxy()],
  // 部署到 Nginx 子目录时可通过 VITE_BASE=/douyin/ npm run build
  base,
})
