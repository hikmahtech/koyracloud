import { fmtAgo, fmtDateTime, fmtFull } from "../time";

// A time in the viewer's zone. Hover shows the zone and the UTC time.
export default function Time({ value, ago = false, seconds = false, className }) {
  if (!value) return <span className={className}>—</span>;
  return (
    <time dateTime={value} title={fmtFull(value)} className={className}>
      {ago ? fmtAgo(value) : fmtDateTime(value, { seconds })}
    </time>
  );
}
