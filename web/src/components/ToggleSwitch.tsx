export interface ToggleSwitchProps {
  checked: boolean;
  onChange?: (next: boolean) => void;
  "aria-label": string;
  disabled?: boolean;
  title?: string;
  className?: string;
}

export function ToggleSwitch({
  checked,
  onChange,
  "aria-label": ariaLabel,
  disabled = false,
  title,
  className,
}: ToggleSwitchProps) {
  const cls = ["sw", checked ? "on" : "", className].filter(Boolean).join(" ");
  return (
    <button
      type="button"
      role="switch"
      className={cls}
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      title={title}
      onClick={() => {
        if (!disabled) onChange?.(!checked);
      }}
    />
  );
}
