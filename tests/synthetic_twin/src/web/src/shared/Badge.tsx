export const Badge = ({ count, label }: { count: number; label: string }) => (
  <span className="badge" aria-label={label}>
    {count}
  </span>
);
