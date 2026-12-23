// One way to show a failed API call, so no page swallows one (#92).

// FastAPI's detail is a string (HTTPException) or a list of field errors (422).
export function errorText(err, fallback = "Request failed") {
  const d = err?.response?.data?.detail;
  if (typeof d === "string" && d) return d;
  if (Array.isArray(d) && d.length)
    return d.map((x) => String(x.msg || "").replace(/^Value error, /, "")).join("; ");
  const status = err?.response?.status;
  return status ? `${fallback} (HTTP ${status})` : `${fallback}: ${err?.message || "network error"}`;
}

// Under a button: the error of its last click, gone on the next try.
export function MutError({ mut, fallback, className = "text-xs" }) {
  if (!mut.isError) return null;
  return <p role="alert" className={`text-[var(--color-danger)] ${className}`}>{errorText(mut.error, fallback)}</p>;
}

// Beside a list or pane whose read failed. Never render "empty" for a failed read.
// React Query keeps the last good data after a failed refresh: keep showing it.
export function LoadError({ query, what }) {
  return (
    <div role="alert" className="card px-4 py-3 text-sm text-[var(--color-danger)] flex items-center justify-between gap-3 flex-wrap">
      <span>Couldn’t {query.data === undefined ? "load" : "refresh"} {what}: {errorText(query.error)}</span>
      <button onClick={() => query.refetch()} disabled={query.isFetching} className="text-xs text-acid hover:underline linkbtn">
        {query.isFetching ? "retrying…" : "retry"}
      </button>
    </div>
  );
}
