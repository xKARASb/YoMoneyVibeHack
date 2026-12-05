import type { BadgeVariant } from '../utils/format';

interface StatusBadgeProps {
  label: string;
  variant?: BadgeVariant;
}

export function StatusBadge({ label, variant = 'neutral' }: StatusBadgeProps) {
  return <span className={`yk-badge yk-badge-${variant}`}>{label}</span>;
}
