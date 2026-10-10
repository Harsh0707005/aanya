"use client";

/**
 * The notch, as it looks at the top of a Mac while aanya works: a black
 * silhouette that widens to show she is listening (live bars), thinking
 * (three dots), talking (her words) or has something to tell you.
 * Pure presentation; the parent decides the state.
 */

export type NotchState = "idle" | "listening" | "thinking" | "speaking" | "alert";

type Props = {
  state: NotchState;
  text?: string;
  small?: boolean;
};

const BARS = 9;

export default function Notch({ state, text = "", small = false }: Props) {
  return (
    <div
      className={`notch notch--${state}${small ? " notch--small" : ""}`}
      role="img"
      aria-label={
        state === "idle"
          ? "The notch, quiet"
          : state === "listening"
            ? "The notch: aanya is listening"
            : state === "thinking"
              ? "The notch: aanya is working on it"
              : `The notch: ${text}`
      }
    >
      <div className="notch-band" aria-hidden="true">
        <span className="notch-cam" />
      </div>
      <div className="notch-body" aria-hidden="true">
        {state === "listening" ? (
          <span className="notch-bars">
            {Array.from({ length: BARS }, (_, i) => (
              <span key={i} style={{ animationDelay: `${(i * 97) % 520}ms` }} />
            ))}
          </span>
        ) : null}
        {state === "thinking" ? (
          <span className="notch-dots">
            <span />
            <span />
            <span />
          </span>
        ) : null}
        {state === "speaking" || state === "alert" ? (
          <span className="notch-text">
            {state === "alert" ? <span className="notch-ping" /> : null}
            {text}
          </span>
        ) : null}
      </div>
    </div>
  );
}
