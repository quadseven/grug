import type { ReactNode } from "react";

export interface NavActionButtonProps {
  active?: boolean;
  onClick: () => void;
  children: ReactNode;
  className?: string;
}

export function NavActionButton({
  active = false,
  onClick,
  children,
  className,
}: NavActionButtonProps) {
  const cls = [active ? "active" : "", className].filter(Boolean).join(" ") || undefined;
  return (
    <button
      type="button"
      className={cls}
      aria-current={active ? "page" : undefined}
      onClick={onClick}
    >
      {children}
    </button>
  );
}
