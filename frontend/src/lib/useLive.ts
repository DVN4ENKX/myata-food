import { useEffect, useRef, useState } from 'react'
import { api, getToken } from './api'

type Handler = (event: string, data: unknown) => void

/** Subscribes to a backend channel; reconnects with backoff while signed in. */
export function useLiveChannel(channel: 'occupancy' | 'kitchen' | null, onMessage: Handler): boolean {
  const [online, setOnline] = useState(false)
  const handlerRef = useRef(onMessage)
  handlerRef.current = onMessage

  useEffect(() => {
    if (!channel) return
    if (!getToken()) return

    let socket: WebSocket | null = null
    let closed = false
    let retry = 0
    let timer: number | undefined
    let heartbeat: number | undefined
    let pongTimeout: number | undefined

    const clearTimers = () => {
      if (heartbeat) {
        window.clearInterval(heartbeat)
        heartbeat = undefined
      }
      if (pongTimeout) {
        window.clearTimeout(pongTimeout)
        pongTimeout = undefined
      }
    }

    const scheduleReconnect = () => {
      if (closed || !getToken()) return
      retry += 1
      timer = window.setTimeout(() => void connect(), Math.min(1000 * 2 ** (retry - 1), 15000))
    }

    const connect = async () => {
      if (closed) return
      const currentToken = getToken()
      if (!currentToken) return

      let qs: string
      try {
        const res = await api.post<{ ticket: string }>('/auth/ws-ticket')
        qs = `ticket=${encodeURIComponent(res.ticket)}`
      } catch {
        if (!getToken() || closed) return
        qs = `token=${encodeURIComponent(currentToken)}`
      }
      if (closed) return

      const protocol = window.location.protocol === 'https:' ? 'wss' : 'ws'
      const url = `${protocol}://${window.location.host}/api/ws/${channel}?${qs}`
      socket = new WebSocket(url)

      socket.onopen = () => {
        retry = 0
        setOnline(true)
        // proxies drop idle sockets: expect a "pong" within 10s of every "ping"
        heartbeat = window.setInterval(() => {
          if (socket?.readyState === WebSocket.OPEN) {
            socket.send('ping')
            if (pongTimeout) window.clearTimeout(pongTimeout)
            pongTimeout = window.setTimeout(() => socket?.close(), 10000)
          }
        }, 25000)
      }
      socket.onmessage = (event) => {
        try {
          const parsed = JSON.parse(event.data) as { event: string; data: unknown }
          if (parsed.event === 'pong') {
            if (pongTimeout) {
              window.clearTimeout(pongTimeout)
              pongTimeout = undefined
            }
            return
          }
          handlerRef.current(parsed.event, parsed.data)
        } catch {
          /* ignore malformed frames */
        }
      }
      socket.onclose = (ev) => {
        setOnline(false)
        clearTimers()
        if (closed || ev.code === 1008 || !getToken()) return
        scheduleReconnect()
      }
      socket.onerror = () => socket?.close()
    }

    void connect()
    return () => {
      closed = true
      if (timer) window.clearTimeout(timer)
      clearTimers()
      socket?.close()
    }
  }, [channel])

  return online
}
