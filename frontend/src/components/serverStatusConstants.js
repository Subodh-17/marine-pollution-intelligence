// Bounded waits for a sleeping free server. Measured 2026-12-29: 105 s from the first request to ready, because the host
// refuses early requests while it limits wake-ups. So the waits add up to about three minutes and start slowly.
// Zero infinite loops and zero keep-alive traffic after the server reports ready.
export const WAKE_BACKOFF_SCHEDULE_MS = [5000, 10000, 15000, 15000, 15000, 20000, 20000, 20000, 20000, 20000, 20000]
