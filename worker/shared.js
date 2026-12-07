/** Wspólne helpery HTTP / D1 dla Workera. */

export function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export function isD1QuotaError(err) {
  const msg = String(err?.message || err || "");
  return /daily row write limit|free tier|exceeded D1/i.test(msg);
}
