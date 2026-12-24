
// A new request id under the caller's prefix. crypto.randomUUID exists only in a secure context
// (HTTPS or loopback), so a page opened any other way needs the fallback.
function freshId(prefix) { return prefix + (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random()); }
