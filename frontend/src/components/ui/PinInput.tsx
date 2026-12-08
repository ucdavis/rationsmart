"use client";

import { useRef, useState, KeyboardEvent, ClipboardEvent } from "react";
import { LEGACY_PIN_LENGTH, PIN_LENGTH } from "@/lib/validators";
import { COLORS } from "@/lib/colors";
import { useT } from "@/lib/i18n-ui";

interface PinInputProps {
  value: string;
  onChange: (val: string) => void;
  onComplete?: (val: string) => void;
  disabled?: boolean;
  /**
   * Number of digit boxes to render. Defaults to 6 for the v1 backend.
   * Set to 4 only when rendering the legacy "old PIN" field on the
   * /set-new-pin migration screen (where the user enters their existing
   * 4-digit PIN before choosing a new 6-digit one).
   */
  length?: number;
  /**
   * When true, digits are shown in clear text (type="text") instead of the
   * masked default (type="password"). Driven by the eye/reveal toggle on the
   * login + register screens so the user can verify what they typed. Defaults
   * to false — masked entry stays the default everywhere else.
   */
  reveal?: boolean;
  /** Accessible name for the group, e.g. "PIN" or "Confirm PIN". Each box is announced as "<label> digit N of M". */
  label?: string;
}

export default function PinInput({
  value,
  onChange,
  onComplete,
  disabled = false,
  length = PIN_LENGTH,
  reveal = false,
  label = "PIN",
}: PinInputProps) {
  const t = useT();
  // The number of refs has to be stable across renders, so we allocate
  // up to 6 ref slots and slice the visible set below. This keeps the
  // useRef call order constant (React rules of hooks).
  const r0 = useRef<HTMLInputElement>(null);
  const r1 = useRef<HTMLInputElement>(null);
  const r2 = useRef<HTMLInputElement>(null);
  const r3 = useRef<HTMLInputElement>(null);
  const r4 = useRef<HTMLInputElement>(null);
  const r5 = useRef<HTMLInputElement>(null);
  const allRefs = [r0, r1, r2, r3, r4, r5];
  const refs = allRefs.slice(0, length);

  const indices = Array.from({ length }, (_, i) => i);
  const lastIndex = length - 1;
  const toBoxes = (v: string) => indices.map((i) => v[i] ?? "");

  // Each box keeps its own digit, so clearing a box in the middle leaves it
  // blank instead of pulling the later digits left into it. The parent only
  // ever gets the digits BEFORE the first blank box: a PIN with a gap reads
  // as incomplete (every screen checks the length), never as a shorter PIN.
  const [boxes, setBoxes] = useState<string[]>(() => toBoxes(value));
  const [sent, setSent] = useState(value);
  // The parent changed the value itself (cleared it after an error, restored
  // it): show that value. Adjusting state during render, per the React docs.
  if (value !== sent) {
    setSent(value);
    setBoxes(toBoxes(value));
  }

  const commit = (next: string[]) => {
    const firstBlank = next.indexOf("");
    const pin = next.slice(0, firstBlank === -1 ? length : firstBlank).join("");
    setBoxes(next);
    setSent(pin);
    onChange(pin);
    if (pin.length === length) onComplete?.(pin);
  };

  const handleChange = (index: number, char: string) => {
    if (disabled) return;
    if (!/^\d?$/.test(char)) return;
    const next = boxes.slice();
    next[index] = char;
    commit(next);
    if (char && index < lastIndex) {
      refs[index + 1]?.current?.focus();
    }
  };

  const handleKeyDown = (index: number, e: KeyboardEvent<HTMLInputElement>) => {
    if (disabled) return;
    if (e.key === "Backspace") {
      if (!boxes[index] && index > 0) {
        const next = boxes.slice();
        next[index - 1] = "";
        commit(next);
        refs[index - 1]?.current?.focus();
      }
    } else if (e.key === "ArrowLeft" && index > 0) {
      refs[index - 1]?.current?.focus();
    } else if (e.key === "ArrowRight" && index < lastIndex) {
      refs[index + 1]?.current?.focus();
    }
  };

  const handlePaste = (e: ClipboardEvent<HTMLInputElement>) => {
    if (disabled) return;
    e.preventDefault();
    const pasted = e.clipboardData.getData("text").replace(/\D/g, "").slice(0, length);
    commit(toBoxes(pasted));
    const focusIndex = Math.min(pasted.length, lastIndex);
    refs[focusIndex]?.current?.focus();
  };

  // 6 boxes is the new default; the row is narrower per box so the strip
  // still fits the same 480-px column without overflow. The 4-box legacy
  // variant keeps the old generous spacing.
  const gapClass = length === LEGACY_PIN_LENGTH ? "gap-3" : "gap-2";
  const boxMaxWidth = length === LEGACY_PIN_LENGTH ? 72 : 52;

  return (
    <div role="group" aria-label={label} className={`flex ${gapClass} justify-between px-3`}>
      {indices.map((index) => (
        <input
          key={index}
          ref={refs[index]}
          type={reveal ? "text" : "password"}
          inputMode="numeric"
          // Single digits must not be offered to password managers to save.
          autoComplete="off"
          aria-label={t("${label} digit ${n} of ${total}")
            .replace("${label}", label)
            .replace("${n}", String(index + 1))
            .replace("${total}", String(length))}
          maxLength={1}
          value={boxes[index] ?? ""}
          onChange={(e) => handleChange(index, e.target.value)}
          onKeyDown={(e) => handleKeyDown(index, e)}
          onPaste={handlePaste}
          onFocus={(e) => e.target.select()}
          disabled={disabled}
          className="flex-1 h-14 text-center text-lg font-bold rounded-2xl border-none focus:outline-none focus:ring-2 focus:ring-primary-dark transition-all"
          style={{
            backgroundColor: disabled ? COLORS.brightGray : COLORS.americanDiamond,
            color: disabled ? COLORS.spanishGray : COLORS.raisinBlack,
            opacity: disabled ? 0.55 : 1,
            cursor: disabled ? "not-allowed" : "text",
            maxWidth: boxMaxWidth,
          }}
        />
      ))}
    </div>
  );
}
