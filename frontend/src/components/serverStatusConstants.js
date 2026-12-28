// Bounded exponential backoff for free-tier cold starts (~30-60s Render sleep wake window).
// Zero infinite loops and zero keep-alive traffic after the server reports ready.
export const WAKE_BACKOFF_SCHEDULE_MS = [2000, 4000, 6000, 8000, 10000, 12000, 15000, 15000]
