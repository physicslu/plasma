import type { ProgrammingSource } from "../engineering/bundle-programming-api";
import "./programming-source-selector.css";

export const PROGRAMMING_SOURCES: Array<{ value: ProgrammingSource; label: string }> = [
  { value: "project", label: "Project" },
  { value: "quick", label: "Quick Programming" },
  { value: "image", label: "Programming Image" },
  { value: "bundle", label: "Bundle" },
];

export const PROGRAMMING_SOURCE_ACCEPT: Record<ProgrammingSource, string> = {
  image: ".bin,.hex,application/octet-stream",
  quick: ".bin,.hex,application/octet-stream",
  project: ".bin,.hex,application/octet-stream",
  bundle: ".zip,application/zip",
};

/**
 * Shared by EMode and PMode: mutually exclusive Programming Sources. A Project
 * or Quick Programming needs nothing but a file; "Programming Image" and
 * "Bundle" keep every setting of a single Batch open.
 */
export function ProgrammingSourceSelector({
  value,
  onChange,
  disabled,
  ariaLabel,
}: {
  value: ProgrammingSource;
  onChange: (source: ProgrammingSource) => void;
  disabled: boolean;
  ariaLabel: string;
}) {
  return (
    <div className="programmingSourceSelector" role="radiogroup" aria-label={ariaLabel}>
      {PROGRAMMING_SOURCES.map(source => (
        <button
          key={source.value}
          type="button"
          role="radio"
          aria-checked={value === source.value}
          data-programming-source={source.value}
          className={value === source.value ? "is-selected" : ""}
          disabled={disabled}
          onClick={() => { if (value !== source.value) onChange(source.value); }}
        >
          {source.label}
        </button>
      ))}
    </div>
  );
}
