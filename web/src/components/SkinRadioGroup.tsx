import { useRef, type KeyboardEvent } from "react";

const FALLBACK_SKIN_IMG = "/assets/thumb/grug-angry.webp";
const SAFE_BASENAME_RE = /^[a-zA-Z0-9_-]+\.(?:png|webp)$/;
const SAFE_ASSET_PATH_RE = /^\/assets\/(?:thumb\/)?[a-zA-Z0-9_-]+\.(?:png|webp)$/;

function resolveSkinImageSrc(img: string): string {
  if (SAFE_ASSET_PATH_RE.test(img)) return img;
  if (SAFE_BASENAME_RE.test(img)) return `/assets/${img}`;
  return FALLBACK_SKIN_IMG;
}

export interface SkinOption {
  id: string;
  cap: string;
  img: string;
}

export interface SkinRadioGroupProps {
  options: readonly SkinOption[];
  value: string;
  onChange: (option: SkinOption) => void;
  "aria-label"?: string;
}

export function SkinRadioGroup({
  options,
  value,
  onChange,
  "aria-label": ariaLabel = "Active skin",
}: SkinRadioGroupProps) {
  const btnRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const selectedIndex = options.findIndex((o) => o.id === value);
  const tabStopIndex = selectedIndex >= 0 ? selectedIndex : 0;

  const handleKeyDown = (e: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (options.length === 0) return;
    let nextIndex: number | null = null;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") {
      nextIndex = (index + 1) % options.length;
    } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
      nextIndex = (index - 1 + options.length) % options.length;
    } else if (e.key === "Home") {
      nextIndex = 0;
    } else if (e.key === "End") {
      nextIndex = options.length - 1;
    }
    if (nextIndex === null) return;
    e.preventDefault();
    btnRefs.current[nextIndex]?.focus();
    onChange(options[nextIndex]);
  };

  return (
    <div className="skins" role="radiogroup" aria-label={ariaLabel}>
      {options.map((option, index) => {
        const selected = option.id === value;
        return (
          <button
            key={option.id}
            ref={(el) => {
              btnRefs.current[index] = el;
            }}
            type="button"
            role="radio"
            aria-checked={selected}
            tabIndex={index === tabStopIndex ? 0 : -1}
            className={`skin${selected ? " act" : ""}`}
            onClick={() => onChange(option)}
            onKeyDown={(e) => handleKeyDown(e, index)}
          >
            <span className="art">
              <img
                src={resolveSkinImageSrc(option.img)}
                alt=""
                loading="lazy"
                decoding="async"
              />
            </span>
            <span className="cap">{option.cap}</span>
          </button>
        );
      })}
    </div>
  );
}
