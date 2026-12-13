interface ToggleSwitchBaseProps {
  checked: boolean;
  onChange?: (next: boolean) => void;
  "aria-describedby"?: string;
  disabled?: boolean;
  title?: string;
  className?: string;
  id?: string;
}

type ToggleSwitchLabelProps =
  | { "aria-label": string; "aria-labelledby"?: never }
  | { "aria-labelledby": string; "aria-label"?: never };

export type ToggleSwitchProps = ToggleSwitchBaseProps & ToggleSwitchLabelProps;

export function ToggleSwitch({
  checked,
  onChange,
  "aria-label": ariaLabel,
  "aria-labelledby": ariaLabelledBy,
  "aria-describedby": ariaDescribedBy,
  disabled = false,
  title,
  className,
  id,
}: ToggleSwitchProps) {
  const cls = ["sw", checked ? "on" : "", className].filter(Boolean).join(" ");
  return (
    <button
      id={id}
      type="button"
      role="switch"
      className={cls}
      aria-checked={checked}
      aria-label={ariaLabel}
      aria-labelledby={ariaLabelledBy}
      aria-describedby={ariaDescribedBy}
      disabled={disabled}
      title={title}
      onClick={() => {
        if (!disabled) onChange?.(!checked);
      }}
    />
  );
}
