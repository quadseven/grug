import { useId, type CSSProperties, type ReactNode } from "react";

export interface FormFieldIds {
  /** Unique ID for a native input/select/textarea paired with `<label htmlFor={id}>`. */
  id: string;
  /** Unique ID of the visible label element for `aria-labelledby` on custom controls. */
  labelId: string;
  /** Unique ID of the description element when `description` is provided, for `aria-describedby`. */
  descriptionId: string | undefined;
}

export interface FormFieldProps {
  /** Required visible label text for the field. */
  label: string;
  /** Optional helper/description content rendered beneath the label. */
  description?: ReactNode;
  /**
   * Controls how the visible label is associated with the control:
   * - `"label"` (default): renders `<label htmlFor={id}>` for native inputs/selects (WCAG H44).
   * - `"labelledby"`: renders `<b id={labelId}>` for ARIA widgets wired via `aria-labelledby` (WCAG ARIA16).
   */
  labeling?: "label" | "labelledby";
  className?: string;
  style?: CSSProperties;
  children: (ids: FormFieldIds) => ReactNode;
}

export function FormField({
  label,
  description,
  labeling = "label",
  className,
  style,
  children,
}: FormFieldProps) {
  const baseId = useId();
  const id = `${baseId}-control`;
  const labelId = `${baseId}-label`;
  const descriptionId = description !== undefined ? `${baseId}-desc` : undefined;
  const fieldClass = ["field", className].filter(Boolean).join(" ");

  return (
    <div className={fieldClass} style={style}>
      <div className="lbl">
        {labeling === "label" ? (
          <label htmlFor={id} id={labelId}><b>{label}</b></label>
        ) : (
          <b id={labelId}>{label}</b>
        )}
        {description !== undefined && <span id={descriptionId}>{description}</span>}
      </div>
      {children({ id, labelId, descriptionId })}
    </div>
  );
}
